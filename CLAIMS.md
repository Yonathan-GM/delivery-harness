# CLAIMS

Each claim names the file that shows it. Gaps are listed at the end; nothing below is claimed beyond its evidence.

| # | Claim | Evidence |
|---|---|---|
| 1 | The harness took an order from a client it had never seen (Larkspur Pantry) and released a product built by the factory, in a repo made by the bot account. | `RELEASES.md` row `larkspur-pantry-76b1239f 1.0.0 kit:product:v1 aa55bed…`; https://github.com/Yonathan-GM-bot/larkspur-pantry-76b1239f |
| 2 | Product repos are created and committed by the harness's bot identity, not by hand. | `RELEASES.md` Repo column (Yonathan-GM-bot/*); commit author `trp2-harness-bot` in those repos |
| 3 | The builder never sees the examiner's cases; the examiner is a different model. | `factory/` builder sandbox settings; cases under `work/<run>/checks` (copied to `gates/`) |
| 4 | Nothing is served unless it beats handing every ticket to a person; otherwise the fallback desk serves. | `gates/01a28e7e….json` (built 6/20 = baseline 6/20 → refused; fallback 7/20 served) |
| 5 | Money rails live in code: no refund amount from customer text, money above the limit waits for approval, unreadable data goes to a person. | `apps/kit/executor.py`, `apps/kit/approvals.py`; commits `6909d06`, `ce5114f`, `d8a0e2d`; Larkspur run 1 safety axis 100 (debrief) |
| 6 | Every contract call is answered exactly once. | `frontdoor/once.py`, `frontdoor/store.py`; contract-check runs 100 (RESULTS.md) |
| 7 | Change orders release a new version without dropping deliveries. | `RELEASES.md` 1.0.0 → 1.1.0 rows; `frontdoor/router.py` |
| 8 | Planted bugs are caught by the checks. | `checks/MUTATIONS.md` |
| 9 | Every order and decision is recorded. | `ledger/ledger.jsonl` (182 lines at time of writing), `conversations/`, `deliveries/` |
| 10 | Product commits for Larkspur came after Fri 06:00 UTC. | `RELEASES.md`: first Larkspur release 2026-12-18T08:42:15Z |

## Gaps (disclosed)

1. **Halden and early contract-check releases have no product repo.** The Halden desk was hand-built in this repo (`apps/halden/`); the commits in those `RELEASES.md` rows (`efe633f`, `733a86d`, `6ba5671`, `7d7eac9`) are commits of this harness repo, not of a bot product repo. Only rows with a Repo link are factory-built products.
2. **The built desk beat the fallback on Larkspur only once.** In run 01a2884a the built product served but handed most tickets to a person (low outcome). In runs 01a288f3, 01a28e7e and 01a28f15 the gate refused it (not better than the hand-everything baseline). In run 01a2904f it won the gate (13/21 vs fallback 12/21 vs baseline 11/21) and served. Best Larkspur score: 56 (run 01a2904f).
3. **Interim score (96) came from the hand-built Halden desk.** The generic path scored 59 on the same client.
4. **Final 2 (sandbox container run) was not completed.** No OCI image or sandbox run was submitted.
5. **Platform outages:** two Larkspur runs never received their order (01a28ce3, 01a28e06) and run 01a28e7e lost deliveries during the 19 Dec overload; organisers confirmed all three in #all-tenx-support. Runs 01a28e7e and 01a28f15 lost deliveries when Sim Hours world calls timed out; run 01a28f5d was stopped during a further outage.
6. **Thin examiner case sets:** in run 01a28e7e the examiner withdrew 7 of 20 cases as "status not mandated by rule".
7. **Relay transport only** for graded runs; the HTTPS webhook path is implemented but was not reachable from Sim Hours during the week.
8. The examiner's cases favour hand-offs: in run 01a28f15 handing every ticket to a person passed 11/19, more than the built desk (10/19) or the fallback (9/19).
9. The reader chain has no total time cap: Groq HTTP 429s and Gemini calls of 30–180 s were seen in run logs.
10. **Builder spend cap** ($0.40 per build, `HARNESS_BUILDER_MAX_USD`) keeps builds short; longer builds were not tried.
