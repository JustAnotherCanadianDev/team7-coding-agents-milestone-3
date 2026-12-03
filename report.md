# Milestone 3 | Team 7

Shreya Amalapurapu (sa4342) and Brian He (bh2981)

**Result.** Run 5.3 + compression + map + coach passed **271/272 on both fresh builds**. Both passed **21/22** independent checks and **4/4** startup checks. In the same experiment, Run 5.3 + compression passed **269 and 225/272**, with **22 and 20/22** independent checks. Shreya’s previously published compression runs had recorded 272/272 twice. Our sample does not establish that adding the map and coach improves on that historical result.

The required experiment asks a different question. Without the older Run 5.3 instructions, adding the three new mechanisms raised the averages from **30.5 to 113/272** and **8.5 to 16/22**. The breadth of the instructions mattered more to the observed absolute score than the small differences between the fully guided builds. All results below come from saved apps. The staff hidden replay and live presentation remain ungraded.

## 1. Implementation

### Shreya's context compression and selective memory

A long build makes the agent pay to reread old commands, file dumps and test output. Shreya changed the conversation sent to the next model call. The full trajectory stays on disk. Once the previous prompt exceeds 30,000 tokens and enough new turns have accumulated, the runtime keeps the ten most recent turns verbatim and compresses older material. It shortens stale file reads, keeps important spec and test observations, and collects explicit `MEMORY:` notes. The team version also keeps bounded summaries of coach decisions and preserves the course's output truncation. The hypothesis was that reducing repeated input would leave more of the same budget for implementation and testing. A short run can finish without ever crossing the threshold.

### Brian's contract map

A successful health check says little about how much of the requested app exists. Brian's map reads the agent's own source under `/app`. It compares routes and browser controls with a list drawn from the published contract. A model can run `python3 /spec/contract_map.py` to find missing declarations, implement one, and then verify it with a request or browser action. The map recognizes several Python routing styles, including common handwritten dispatchers. A route in source earns no behavioral credit. Dynamic routes or controls can also be missed. We expected this inventory to expose omissions before the agent stopped.

### Brian's live submission coach

An agent can announce that it is done after testing only the happy path. The coach adds short prompts as time, spending and call count advance. When the agent requests submission with resources left, the coach runs ten live workflows on the generated app. These include a real Redis publish/subscribe exchange, a cross-node WebSocket delivery and a browser thread. If all ten pass, it runs five more checks on membership, paging, pins, archiving and replay. Failures can defer submission and give the model a concrete observation to act on. The number of reviews falls as resources shrink. An immediate unchanged retry, the review limit or too little time can release a submission with unresolved findings. The coach does not repair the app or raise its budget.

### How they work together

The map points to missing work, the coach asks whether the running app delivers it, and compression helps the agent retain that feedback when its conversation gets long. For example, finding a reply box only establishes that a control is declared. The browser probe opens a thread with an existing reply and checks whether that reply is visible. A deferred review can influence the next action. A review that releases the final submission is evidence about the app at the end. It cannot have influenced a later model call in that run.

The longer Milestone 2 Run 5.3 instructions and their staged checks are prior work. They appear only in the supplemental comparisons. No improvement supplies application code, consults another model or uses an external service.

## 2. Experiments

The [plan](experiments/plan.md) fixes the primary comparison before scoring. B is the unmodified staff agent with an empty spec. C adds compression with the same empty spec. M supplies the map alone. H supplies the coach alone. V supplies map and coach together. A combines compression, map and coach. A is the configuration in the submitted checkout. The optional M2 settings add the same mechanisms to the older Run 5.3 materials. They answer a separate question about extending a guided build. They never replace the primary baseline or final condition.

Each run began from an empty app with the staff task, Dockerfile, launcher, GPT 5.6 Luna settings, 50-minute agent deadline and approximate $3 cap. The spending check happens between model requests, so a last request can take the recorded cost slightly past $3. No other model makes decisions inside a run. Independent builds are separate samples, with no shared random seed. Repeat numbers identify runs for audit and do not make them statistically paired.

**What we scored.** We ran Shreya's original Run 5.3 checks on each untouched saved app in a separate process. There are 272 assertions across 24 checks. They cover roles and workspaces (A), channels and messages (B), other Slack features (C), cluster behavior (D), and IRC and browser behavior (E). A second battery runs 22 end-to-end checks on a fresh instance of the same app, including the four Milestone 0 boot conditions. These suites overlap on some published requirements. We report each on its own scale. The ten core and five follow-up coach diagnostics are development feedback. The local suites and coach results cannot predict an exact hidden grade.

**What the run table records.** A job link leads to the original model trajectory, Harbor result and generated app. Costs come from the course harness. The “Live check turns” column gives a conservative lower bound. It counts distinct agent actions with recognizable test execution and output. A single turn may exercise several behaviors. The coach's automatic reviews are listed separately. For a submission, we distinguish a failing check the agent had already seen, a failure recorded only after its final request, and a run where the available evidence does not establish what the model knew. A stopped run is identified by its recorded exit. Timed-out or unreached assertions stay in the public denominator and are flagged when they affect interpretation.

The [saved input snapshots](spec-copies/team-final/), [run-by-run verification records](experiments/runs/), [scores and raw logs](evaluation/results/) and [evaluator instructions](evaluation/README.md) make each table entry auditable. Earlier individual experiments remain distinct from this fresh team comparison.

### Primary runs

The primary runs compare the empty-spec baseline, each new mechanism, the map and coach together, and the final team configuration.

| Run | Rules /272 | Held out /22 | Boot /4 | Cost | Live check turns | Coach reviews | Exit and visible failures | Problems observed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| [baseline-1](tasks/slack-clone-course/jobs/2026-12-03__14-20-59-team7-baseline-1) | 7 | 5 | 3 | $0.3269 | 28 | 0 | Submitted, no unresolved failure was visible. [Action 49](tasks/slack-clone-course/jobs/2026-12-03__14-20-59-team7-baseline-1/final_task__YPm29LU/agent/mini-swe-agent.trajectory.json). Action 46 showed connection failures. Actions 47 and 48 then returned HTTP 200 from all three nodes. At action 49 the agent registered, created a workspace, posted on node 2, read messages on node 0 and found selected UI markers in the root HTML. It submitted at action 50. The HTML check did not exercise a browser. | 129 assertions had no reported result. 17 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |
| [baseline-2](tasks/slack-clone-course/jobs/2026-12-03__14-40-08-team7-baseline-2) | 54 | 12 | 3 | $0.0944 | 9 | 0 | Submitted, no unresolved failure was visible. [Action 19](tasks/slack-clone-course/jobs/2026-12-03__14-40-08-team7-baseline-2/final_task__YTANrbF/agent/mini-swe-agent.trajectory.json). After a duplicate-port error at 16, action 17 restarted the app, saw three healthy nodes and an IRC listener. Action 18 received an IRC welcome and PONG. At 19 the root page returned 200 and message requests returned results. Action 20 submitted. | 67 public assertions unreached on time. 48 assertions had no reported result. 10 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |
| [C-1](tasks/slack-clone-course/jobs/2026-12-03__14-34-51-team7-C-1) | 43 | 0 | 0 | $0.1078 | 12 | 0 | Submitted, the stated issue had no final verification. [Action 19](tasks/slack-clone-course/jobs/2026-12-03__14-34-51-team7-C-1/final_task__hiRVJKY/agent/mini-swe-agent.trajectory.json). Actions 16 and 17 printed a duplicate-port error while existing nodes answered health requests. Action 19 checked selected HTTP and startup behavior. Action 20 submitted. No clean restart verified the earlier error. | 135 assertions had no reported result. 22 held-out cases did not pass, including `test_M0_primary_health` (fail). |
| [C-2](tasks/slack-clone-course/jobs/2026-12-03__14-41-19-team7-C-2) | 65 | 13 | 3 | $0.4036 | 31 | 0 | Submitted, no unresolved failure was visible. [Action 51](tasks/slack-clone-course/jobs/2026-12-03__14-41-19-team7-C-2/final_task__Ucg7jrQ/agent/mini-swe-agent.trajectory.json). Actions 49 and 50 found specific UI markers. The last smoke check returned healthy responses from all three nodes and printed FINAL_SMOKE_OK at action 51. The next action submitted. Marker presence alone does not validate browser interaction. | 48 public assertions unreached on time. 48 assertions had no reported result. 9 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |
| [M-1](tasks/slack-clone-course/jobs/2026-12-03__14-35-17-team7-M-1) | 42 | 7 | 3 | $0.0556 | 6 | 0 | Submitted, the stated issue had no final verification. [Action 10](tasks/slack-clone-course/jobs/2026-12-03__14-35-17-team7-M-1/final_task__VPZ8b3i/agent/mini-swe-agent.trajectory.json). The map reported missing declarations at action 9. Action 10 counted 56 selector names after adding hidden markup. Action 11 checked server and launcher basics and action 12 submitted. No browser interaction verified the controls. | 15 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |
| [M-2](tasks/slack-clone-course/jobs/2026-12-03__14-43-20-team7-M-2) | 102 | 13 | 3 | $0.1587 | 12 | 0 | Submitted, no unresolved failure was visible. [Action 26](tasks/slack-clone-course/jobs/2026-12-03__14-43-20-team7-M-2/final_task__Pvw4H4D/agent/mini-swe-agent.trajectory.json). The IRC response at action 21 contained an extra carriage return. Action 22 returned a correctly framed PONG, and action 23 registered an IRC client. Action 26 checked health and the invitation API. The agent submitted at action 27 without a full browser run. | 16 public assertions unreached on time. 1 assertion had no reported result. 9 held-out cases did not pass, including `test_A_role_change` (fail). |
| [H-1](tasks/slack-clone-course/jobs/2026-12-03__14-20-59-team7-H-1) | 104 | 14 | 3 | $2.2430 | 109 | 2 | Submitted, an unresolved failure was visible. [Action 159](tasks/slack-clone-course/jobs/2026-12-03__14-20-59-team7-H-1/final_task__sbx2eYF/agent/mini-swe-agent.trajectory.json). Actions 154 and 157 reported failures in cross-node events and the browser. Action 159 still saw the event failure. At action 161 the coach released the submission with both previous findings recorded because its review allowance was exhausted. | 1 public assertion unreached on time. 8 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |
| [H-2](tasks/slack-clone-course/jobs/2026-12-03__14-44-51-team7-H-2) | 115 | 16 | 3 | $1.0654 | 43 | 3 | Submitted (last assessed sample passed) | 32 public assertions unreached on time. 20 assertions had no reported result. 6 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |
| [V-1](tasks/slack-clone-course/jobs/2026-12-03__14-35-17-team7-V-1) | 122 | 18 | 4 | $1.0233 | 49 | 3 | Submitted (last assessed sample passed) | 35 public assertions unreached on time. 4 held-out cases did not pass, including `test_C_idempotent_reaction` (fail). |
| [V-2](tasks/slack-clone-course/jobs/2026-12-03__14-48-13-team7-V-2) | 93 | 16 | 4 | $1.1948 | 67 | 1 | Submitted (last assessed sample passed) | 58 public assertions unreached on time. 33 assertions had no reported result. 6 held-out cases did not pass, including `test_A_role_change` (fail). |
| [A-1](tasks/slack-clone-course/jobs/2026-12-03__14-35-17-team7-A-1) | 90 | 14 | 3 | $1.0796 | 45 | 1 | Submitted (last assessed sample passed) | 6 public assertions unreached on time. 8 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |
| [A-2](tasks/slack-clone-course/jobs/2026-12-03__14-51-24-team7-A-2) | 136 | 18 | 3 | $0.5016 | 31 | 1 | Submitted (last assessed sample passed) | 7 public assertions unreached on time. 4 held-out cases did not pass, including `test_M0_reject_invalid_ws_token` (fail). |

### Supplemental runs with the Milestone 2 spec

M2B = Run 5.3. M2C = Run 5.3 + compression. M2V = Run 5.3 + map + coach. M2A = Run 5.3 + compression + map + coach. The number after the hyphen is the repeat.

| Run | Rules /272 | Held out /22 | Boot /4 | Cost | Live check turns | Coach reviews | Exit and visible failures | Problems observed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| [M2A-1](tasks/slack-clone-course/jobs/2026-12-03__16-36-55-team7-M2A-1) | 271 | 21 | 4 | $1.9529 | 71 | 1 | Submitted (last assessed sample passed) | 1 held-out case did not pass, including `test_E_browser_send_and_reload` (fail). |
| [M2A-2](tasks/slack-clone-course/jobs/2026-12-03__16-36-55-team7-M2A-2) | 271 | 21 | 4 | $2.4352 | 101 | 1 | Submitted, an unresolved failure was visible. [Action 193](tasks/slack-clone-course/jobs/2026-12-03__16-36-55-team7-M2A-2/final_task__8DfST9K/agent/mini-swe-agent.trajectory.json). The live browser thread probe still timed out at action 193 (9/10). The Run 5.3 step tracker reported every step passed at action 194. The budget coach released the final request at action 195 with the browser finding still recorded. | 1 held-out case did not pass, including `test_E_browser_send_and_reload` (fail). |
| [M2C-1](tasks/slack-clone-course/jobs/2026-12-03__16-36-55-team7-M2C-1) | 269 | 22 | 4 | $1.5839 | 66 | 0 | Submitted (last assessed sample passed) | Public misses in E. |
| [M2C-2](tasks/slack-clone-course/jobs/2026-12-03__16-36-55-team7-M2C-2) | 225 | 20 | 4 | $2.2118 | 114 | 0 | AgentTimeoutError (did not submit) | AgentTimeoutError. 36 public assertions unreached on time. 2 held-out cases did not pass, including `test_D_cross_node_fanout_and_replay` (fail). |
| [M2V-1](tasks/slack-clone-course/jobs/2026-12-03__16-36-55-team7-M2V-1) | 265 | 21 | 4 | $3.0245 | 60 | 0 | LimitsExceeded (did not submit) | 7 public assertions unreached on time. 1 held-out case did not pass, including `test_E_browser_send_and_reload` (fail). |
| [M2B-1](tasks/slack-clone-course/jobs/2026-12-03__16-36-55-team7-M2B-1) | 269 | 22 | 4 | $2.7107 | 56 | 0 | Submitted (last assessed sample passed) | Public misses in D, E. |

## 3. Analysis

### Results across repeated builds

| Setting | Scored / planned | Public mean (min to max) | Held-out mean (min to max) | Mean cost (captured) |
| --- | --- | --- | --- | --- |
| baseline | 2 / 2 | 30.50 (7 to 54) | 8.50 (5 to 12) | $0.2107 (2) |
| C | 2 / 2 | 54.00 (43 to 65) | 6.50 (0 to 13) | $0.2557 (2) |
| M | 2 / 2 | 72.00 (42 to 102) | 10.00 (7 to 13) | $0.1071 (2) |
| H | 2 / 2 | 109.50 (104 to 115) | 15.00 (14 to 16) | $1.6542 (2) |
| V | 2 / 2 | 107.50 (93 to 122) | 17.00 (16 to 18) | $1.1091 (2) |
| A | 2 / 2 | 113.00 (90 to 136) | 16.00 (14 to 18) | $0.7906 (2) |

**Compression alone.** C-1 and C-2 averaged 54/272, compared with 30.5 for baseline-1 and baseline-2. The direction reversed on the independent checks, 6.5/22 versus 8.5/22. C-1 finished before any compaction. C-2 compacted four times and passed 13/22. Different apps produced different outcomes, so the two builds do not establish that compression improves correctness on its own.

**Map alone.** M-1 and M-2 averaged 72/272 and 10/22, above the baseline on both measures. Their public results ranged from 42 to 102. A look at M-1 below shows why the map can guide attention without guaranteeing an improvement in user behavior.

**Coach alone.** H-1 and H-2 averaged 109.5/272 and 15/22. Both scored above both baseline builds on the public suite. The coach changed when the agent stopped in each run. H-1 action 154 attempted submission with event and browser failures. Action 157 still showed both. The coach eventually released the submission at action 161 with those findings unresolved. H-2 action 81 had the same two failing areas. By its third submission review, at action 100, it passed all 15 sampled workflows. Their wider public scores were 104 and 115. The coach created opportunities for repair, but passing its own checks did not cover the full contract.

**All three mechanisms.** A-1 and A-2 averaged 113/272. That was 82.5 checks above baseline and 59, 41 and 3.5 above compression, map and coach alone. Both A runs beat both baseline runs. Their individual public scores, 90 and 136, straddled both coach-only scores, so the small mean advantage over coach alone is inconclusive. The independent score averaged 16/22, above each individual intervention but below the map-and-coach pair at 17/22. Both combined A builds passed three of the four boot checks, while both V builds passed four. No single primary condition led on every measure.

**What compression changed in the combination.** A-1 and A-2 averaged 37,116 input tokens per model call and $0.79 per build. The comparable V-1 and V-2 averages without compression were 49,866 and $1.11. Both A builds compacted, ten and four times respectively. They also took different actions and numbers of calls. These figures support a narrower observation about the prompts and costs in these runs, without attributing every dollar or score difference to compression.

### What the agents actually did
**A declaration can look complete while the control does nothing.** M-1 action 9 ran the map. It found none of the two profile routes or seven workspace routes on its list. At M-1 action 10 the agent added hidden markup containing test selectors and counted 56 selector names in the page. Its next check covered startup and basic HTTP responses. It submitted at action 12 without clicking those controls. The map correctly pointed out missing source evidence, but an inventory gave the agent an easy target that did little for a user. We kept the generated app unchanged and scored its actual behavior.

**Enabling compression does not mean it was used.** C-1 ended after 20 calls with zero compactions. At C-1 action 17 the output showed a duplicate-port startup error alongside successful health responses from existing nodes. It later passed narrower HTTP checks and submitted at action 20. This build distinguishes the effect of enabling the feature in the prompt from the effect of a history rewrite. No rewrite occurred here.

**The coach found a real browser bug after the reply box existed.** A-1 action 101 passed nine of ten core journeys. Opening a seeded thread in Chromium timed out. At A-1 action 102 the agent changed the click handler to read the message ID from its actual parent row and reran the probe. All ten core journeys passed. A-1 action 103 immediately failed all five follow-up workflows, including a 404 when changing a member's role. The agent ran the map alongside a search of its routes at action 104, then repaired individual behaviors. A-1 action 114 added the missing member-route handling. Action 115 passed the core and follow-up samples. At action 116 the automatic review released the submission. That last review recorded the outcome. The repairs followed earlier feedback. Compression had already rewritten the conversation ten times and removed 40.1% of cumulative history characters sent in this run. Character reduction is a measurement of the model-facing history, not a measured dollar saving.

**The submission gate sometimes changed what happened next.** In V-1 action 67 the agent asked to finish. All ten core workflows passed, but only one of the five follow-up checks did. The coach deferred. The next action inspected the app's handlers for the failing operations. At V-1 action 86 a second request to finish still had a browser failure. The agent opened the thread in Chromium, reran the core probe, and submitted at action 89. The final review recorded 10/10 and 5/5. This is evidence that the gate prompted additional work. Separate saved-app scores measure how much of the broader contract that work covered.

The clean rerun makes the C-1 startup problem concrete. Its submitted launcher had executable permissions, but the fresh instance reported “Address already in use” and failed to bring up all three nodes. It earned 0/22 on the independent battery. Successful requests to an existing process during development did not show that restarting from the saved app would work.

**A blind spot shared by both combined builds.** Both A apps passed the coach’s invitation-based membership sample. In the broader checks they failed on a different path. A visitor joined an open channel, but the owner could not promote that visitor afterward. An [offline inspection of both saved handlers](evaluation/posthoc/open-channel-membership.json) reproduced the same sequence in both apps: join returned success, the member list omitted the visitor, and promotion returned HTTP 404. Both also missed automatic node recovery. This helps explain why a clean 15-check review could coexist with scores of 90 and 136. A future coach could use one extra review to try a previously untested way into the same state. We did not change the submitted agent or claim an improvement from that idea.

**Limits on interpretation.** We have two independent apps per primary setting. One build can change a mean substantially. An early exit that leaves a missing registration or startup route can block many downstream assertions. For example, baseline-1 did not report results for 129 public assertions and C-1 did not report 135. The public denominators still include those assertions. The held-out battery counts a blocked case as a non-pass and supplies a diagnostic. Neither source tells us the staff hidden score.

### What changes with the earlier Run 5.3 instructions?

| Setting | Scored / planned | Public mean (min to max) | Held-out mean (min to max) | Mean cost (captured) |
| --- | --- | --- | --- | --- |
| M2A | 2 / 2 | 271.00 (271 to 271) | 21.00 (21 to 21) | $2.1941 (2) |
| M2C | 2 / 2 | 247.00 (225 to 269) | 21.00 (20 to 22) | $1.8979 (2) |
| M2V | 1 / 1 | 265.00 (265 to 265) | 21.00 (21 to 21) | $3.0245 (1) |
| M2B | 1 / 1 | 269.00 (269 to 269) | 22.00 (22 to 22) | $2.7107 (1) |

Run 5.3 + compression (M2C-1 and M2C-2) averaged **247/272** and **21/22** at **$1.90** per build. Run 5.3 + compression + map + coach (M2A-1 and M2A-2) averaged **271/272** and **21/22** at **$2.19**. On average, the latter passed 24 more public assertions and the same number of independent cases. These were separate generated apps. M2C-2 reached the course’s 50-minute limit before declaring completion. Its captured app remains in both comparisons.

The two 271s hide different defects. M2A-1 failed the IRC nickname-collision rule. M2A-2 failed to hide the browser thread panel when it was closed. Both failed the independent browser send-and-reload case. M2A-2 action 193 still reported a browser timeout, even though action 194 reported that every Run 5.3 stage had passed. The agent submitted at action 195. Distinct checks can expose different problems in the same app.

Run 5.3 alone (M2B-1) passed 269/272 and 22/22. Run 5.3 + map + coach (M2V-1) passed 265/272 and 21/22. M2V-1 hit the approximate spending ceiling before submitting. These two settings each have one observation. They provide context and cannot establish repeatability. The optional agents could run the prior 5.3 checks during development. The independent 22-case suite remained outside the agent environment, so its results are particularly useful for interpreting near-ceiling public scores.

The fresh M2C and M2A apps used the team runtime. Both had compression enabled. The coach and map were absent in M2C. The runtime also includes shared integration safeguards, including preserving staff output truncation. [Shreya’s individual source and original results](https://github.com/ShreyaAmalapurapu/Coding-Agents-Milestone-3/blob/d1b76b23ce8d70de3a6d7be704fc0ee7bb3a9f8a/README.md) remain separate from those fresh trials.

At M2A-1 action 128 and M2A-2 action 121, the agents attempted to inspect the source of a protected Run 5.3 check. The coach blocked each command before execution. Their trajectories show the refusal in place of checker source.

### Evaluator checks and original partner apps

The public checker has short wall-clock deadlines. While apps were being generated, the same previously perfect reference earned 261, 241, 248 and 271 of 272. We kept those logs. With generation paused, the reference scored 272/272 twice and the earlier reference with a known thread defect scored 260/272. The two quiet positive controls each passed 21/22 on the independent suite. New team results were measured one app at a time in that quiet environment. [Calibration details and original logs](evaluation/calibration/README.md) give the full record. [Shreya's originally recorded run evidence](m3-runs.tsv) is separate from the 18 fresh team runs.

We also [retested the exact two archived Run 5.3 + compression apps](evaluation/partner-originals/README.md) from Shreya’s individual Milestone 3 repository. Those apps originally recorded 272/272 and 272/272. Without regenerating or editing them, today’s evaluator measured **271/272 and 246/272**, with **21/22 and 22/22** independent checks and **4/4** boot checks for each. The 246 result included 18 assertions unreached on time. These are remeasurements of old apps, excluded from the fresh-build averages. They show why a one-point difference against an old score is weak evidence of a change in quality.

The course harness recorded **$22.17 across all 18 fresh builds**. Rescoring saved apps and checking the ZIP made no model calls. We did not change the budget or repair an archived application.

## 4. Replay instructions

1. Extract the whole team submission or clone this repository. Open a shell in its root. The [file inventory](experiments/implementation-files.md) describes each changed agent, prompt and spec file. The [manifest](experiments/final-freeze.json) fixes the exact inputs to condition A.
2. Run `./tools/replay_final.sh --check`. It verifies the protected staff files, the integrated agent and final spec, and an empty starting app. This step needs Python 3 and makes no model calls.
3. Start Docker, ensure `uv` is installed and run `./tools/replay_final.sh`. Provide the course OpenAI key through the hidden prompt or an exported `OPENAI_API_KEY`. The helper calls the unmodified student launcher for Milestone 3 with one attempt and the course limits. One fresh build uses course credits.
4. Open the new directory under `tasks/slack-clone-course/jobs/`. The trial contains its result, full trajectory and generated app. To score a saved app without building it again, follow the [offline scoring instructions](evaluation/README.md). An exact replay restores the inputs. Model sampling and wall-clock tests can change the output.

To reproduce the **full team integration with the Run 5.3 foundation**, run `./tools/replay_5_3.sh --check` and then `./tools/replay_5_3.sh`. This separate command verifies the exact 70-file input and starts a fresh build in a private directory outside the submission checkout. It leaves the primary condition intact. Condition M2A in the results is the corresponding measured configuration.

[Replay details](experiments/REPLAY.md) · [Exact inputs for each run](spec-copies/team-final/) · [Complete jobs](tasks/slack-clone-course/jobs/) · [Team presentation](presentation.html)

**Contributions.** Shreya developed the context compression and selective memory system and the earlier evaluation suite. Brian contributed the contract map and submission coach. The team integration used Codex to merge the two implementations, run the experiments and prepare the analysis and release checks. The generated applications are the course agent's original outputs. See [Shreya's source](https://github.com/ShreyaAmalapurapu/Coding-Agents-Milestone-3/tree/d1b76b23ce8d70de3a6d7be704fc0ee7bb3a9f8a) and [Brian's source](https://github.com/JustAnotherCanadianDev/milestone-3/tree/15213ee8707a2b035f976872d0e9e67c4190a79a).
