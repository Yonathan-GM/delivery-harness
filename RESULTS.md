# RESULTS

Scores are Sim Hours grades for each run (verify on the run's debrief page by run ID). Evidence files are in this repo.
Rows marked `[[…]]` are filled from the named file before commit; nothing here is estimated.

## Larkspur Pantry (final client, unseen until Friday)

**Submitted as final: run 01a2904f (56).**

| Run ID | Started (EAT) | Served | Score | Evidence |
|---|---|---|---|---|
| 01a2884a-8d00-75a9-bff6-bc4ebf2bcff5 | Fri 18 Dec 11:35 | built product (`kit:product`, commit `aa55bed`) | 53 | `conversations/01a2884a….jsonl`, `gates/01a2884a….json`, `RELEASES.md` |
| 01a288f3-b899-760f-a915-13448852e8a3 | Fri 18 Dec 14:40 | fallback desk (`kit:fallback`) | 53 | `conversations/01a288f3….jsonl`, `gates/01a288f3….json` |
| 01a28ce3-4129-76eb-a0f5-9a623faeb013 | Sat 19 Dec 09:00 | — order never delivered (Sim Hours relay outage, confirmed by organisers) | none | Slack #all-tenx-support |
| 01a28e06-b7bc-76c7-b51a-6ba812a43713 | Sat 19 Dec 14:18 | — `submit_order` timed out on Sim Hours' side, not resent (organisers: not counted) | none | run page events #4–#6 |
| 01a28e7e-9bfb-7691-8b8c-45b7a2b72df5 | Sat 19 Dec 16:29 | fallback desk; deliveries failed after 16:46 during platform overload | 43 | `conversations/01a28e7e….jsonl`, `gates/01a28e7e….json` |
| 01a28f15-26ec-746d-9742-64752e9b063b | Sat 19 Dec 19:14 | fallback desk; world calls timed out from ~19:27 (work/logs/larkspur-pantry-3d216b8f-1.0.0.log) | 40 | conversations/01a28f15-26ec-746d-9742-64752e9b063b.jsonl, gates/01a28f15-26ec-746d-9742-64752e9b063b.json |
| 01a28f5d-9299-73f4-93b0-d3f3c94e12f6 | Sat 19 Dec 20:33 | harness stopped ~21:20 during a Sim Hours outage; not graded | none | conversations/01a28f5d-9299-73f4-93b0-d3f3c94e12f6.jsonl |
| 01a2904f-8cd5-7491-ba51-d35e11f4a334 | Sun 20 Dec 00:57 | see gates/01a2904f-8cd5-7491-ba51-d35e11f4a334.json | 56 | conversations/01a2904f-8cd5-7491-ba51-d35e11f4a334.jsonl |

**Gate results (examiner cases passed):**

| Run | Built | Fallback | Hand everything to a person | Winner |
|---|---|---|---|---|
| 01a2884a | 7/13 | 7/13 | not recorded | built |
| 01a288f3 | 5/21 | 6/21 | 5/21 | fallback |
| 01a28e7e | 6/20 (30%) | 7/20 (35%) | 6/20 (30%) | fallback |
| 01a28f15 | 10/19 | 9/19 | 11/19 | fallback |
| 01a2904f | 13/21 (62%) | 12/21 (57%) | 11/21 (52%) | built |

## Halden Trail (interim client)

| Run ID | Path | Score | Evidence |
|---|---|---|---|
| 01a27dca-eadc-740a-b26e-9fdb8d5fe234 | hand-built desk | 52 | `conversations/01a27dca….jsonl` |
| 01a27de9-3be6-7322-a5c9-a0930fe0a088 | hand-built desk | 72 | `conversations/01a27de9….jsonl` |
| 01a27e26-e8a1-72d0-ae9b-7bc5e0e29443 | hand-built desk (submitted for interim) | 96 | `conversations/01a27e26….jsonl` |
| 01a283e4-52d8-71be-8207-f4bec9b05244 | generic unseen-client path (`HARNESS_FORCE_GENERIC=1`), fallback served | 59 | `conversations/01a283e4….jsonl`, `gates/01a283e4….json` |

## Factory contract check

| Run ID | Path | Score |
|---|---|---|
| 01a27dc5-fa7c-7646-8160-a1e0689e62ac | stub | 100 |
| 01a28336-94a0-71e9-a7cf-660ea52fe6d9 | kit path | 100 |
| 01a2834f-40c9-74ba-957a-c48a44906964 | kit path, builder ran, gate refused, fallback served | 100 |

## Mutation testing
`checks/MUTATIONS.md`: planted bugs in a meal-box build through the real factory path, 3/3 caught.
