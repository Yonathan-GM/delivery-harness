# TODO (left 2026-12-17, before Friday's Larkspur Pantry run)

## Not finished
- **Comparative gate not run live.** Tested on the fake meal-box client
  (`tests/test_builder.py`) and on Halden's saved mold (built product only; scratch
  scripts). Not yet: one end-to-end generic run through the front door with the real
  builder, to see the `gate-compare` row and both scores in `gate.json`.
- **Examiner on gpt-oss alone, under Groq limits.** On Halden's mold gpt-oss wrote 17 usable
  cases once and 0 another time: the 0 came from 429s (Groq limits, after many runs today)
  and one 413 (request too large for gpt-oss-20b). When no rule has a case the order gets
  the fallback desk (correct, but no comparison). Possible fixes: drop gpt-oss-20b from the
  examiner chain (413), ask for fewer cases per call, wait out a Groq 429 longer for the
  examiner only.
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

## Settings to know on Friday
- `HARNESS_FORCE_GENERIC=1` only for rehearsals; Larkspur takes the generic path anyway.
- Gemini's free quota resets at midnight US Pacific (11:00 Addis); before that the examiner
  runs on gpt-oss (a dead provider is skipped for 5 min: `READER_DOWN_S`).
- Examiner knobs: `EXAMINER_CHAIN`, `EXAMINER_TIMEOUT_S` (180), `EXAMINER_REASONING_EFFORT`
  (medium). Builder cap: `HARNESS_BUILDER_MAX_USD` (0.40 per call).
