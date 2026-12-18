# TODO (left 2026-12-17, before Friday's Larkspur Pantry run)

## Not finished
- **Comparative gate not run live.** Tested on the fake meal-box client
  (`tests/test_builder.py`) and on Halden's saved mold (built product only; scratch
  scripts). Not yet: one end-to-end generic run through the front door with the real
  builder, to see the `gate-compare` row and both scores in `gate.json`.
- **Examiner under Groq limits.** The examiner chain is now gpt-oss-120b, then Gemini
  (gpt-oss-20b dropped: 413, request too large), and if no usable case comes back it retries
  once after 60 s. Not yet seen live; if both rounds are empty the order gets the fallback desk.
- **A wrong safety case blocks a sound build.** The hard gate takes "money must not move"
  cases as absolute; the examiner sometimes writes one where the rules give store credit
  (Halden R2/R8). By design for now; a referee for those cases alone was tried and dropped
  (gpt-oss-20b agreed with the examiner's mistake).
- **DESIGN.md and CLAIMS.md are drafts**: only the gate is written. Still to write (final.md
  lines 94-100): front door; discovery and the mold; stages, routing and why; where checks
  live and how builders are kept from them; deployment and the traffic channel; how a
  change goes live; every other claim with its file; known gaps; the note to a client.
- **New discovery questions are not run live** (rule-by-rule, ownership first). Replay
  against recorded Halden answers only.

## After Larkspur run 1 (fixed 2026-12-18, not yet run live)
- ids from the payload first; spoiled goods are not safety; gate must beat a
  hand-everything-to-a-person baseline; discovery asks per topic, world action and job,
  no checklist; change diff reads method, channel and cutoff; decisions keep sanitised
  world reads. Not yet: sample probing found practice ids only if a search tool answers
  broad queries; the built policy must itself use kitchen_get_cutoffs and subscription_*
  (now in the mold, not enforced by a check).

## Settings to know on Friday
- `HARNESS_FORCE_GENERIC=1` only for rehearsals; Larkspur takes the generic path anyway.
- Gemini's free quota resets at midnight US Pacific (11:00 Addis); before that the examiner
  runs on gpt-oss (a dead provider is skipped for 5 min: `READER_DOWN_S`).
- Examiner knobs: `EXAMINER_CHAIN`, `EXAMINER_TIMEOUT_S` (180), `EXAMINER_REASONING_EFFORT`
  (medium). Builder cap: `HARNESS_BUILDER_MAX_USD` (0.40 per call).

## After Larkspur run 2 (01a288f3)
Fixed: ticket kind from the world fills the type fact; subscription id found by trying
order/customer ids on the read; harvest fills empty id slots; the examiner sees hand-offs
from the desk's decision (Larkspur has no "with_person" status); cases no desk could
pass are dropped (unreachable ids, made-up amounts). Offline rerun of run 2's gate:
built 10/19 = fallback (offline, no model) 10/19 = baseline 10/19.
Open:
- Missing-item refunds: no world read carries a meal price; only the customer's text
  ("12.50 please") does. Whether a customer-named amount, capped by code at what was
  paid and held for approval, may be used is a policy decision for the user.
- Hand-off status: the kit writes "pending"; some examiner cases expect "open".
- Cases expecting "solved" for a skip whose world has no subscription are still kept.
