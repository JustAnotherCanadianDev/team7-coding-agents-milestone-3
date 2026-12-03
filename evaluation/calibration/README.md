# Checking the evaluator

We used saved apps from Shreya’s earlier Milestone 2 Run 5.3. Repeat 2 previously passed 272/272. Repeat 1 previously passed 260/272 and lacked a working thread-opening control. The unchanged apps give us a way to check the evaluator before comparing new builds. Neither reference is a fresh team experiment.

| Replay | App | When | Grader CPUs | Public /272 | Independent /22 | Unreported public rules | Explicit or inferred timeout skips |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [known-reference-1](known-reference-1/) | Positive | Generation running | 3 | 261 | 21 | 0 | 8 |
| [known-reference-2](known-reference-2/) | Positive | Generation running | 3 | 241 | 21 | 20 | 8 |
| [known-reference-3](known-reference-3/) | Positive | Generation running | 7 | 248 | 21 | 0 | 23 |
| [known-reference-4](known-reference-4/) | Positive | Generation running | 7 | 271 | 20 | 0 | 0 |
| [quiet-first-positive-1](quiet-first-positive-1/) | Positive | Before first batch | 7 | 272 | 21 | 0 | 0 |
| [quiet-first-negative](quiet-first-negative/) | Known missing thread control | Before first batch | 7 | 260 | 19 | 0 | 0 |
| [quiet-first-positive-2](quiet-first-positive-2/) | Positive | Before first batch | 7 | 272 | 21 | 0 | 0 |
| [quiet-final-positive](quiet-final-positive/) | Positive | After final batch | 7 | 272 | 21 | 0 | 0 |

Timing categories can overlap unreported rules. Do not add the last two columns. Each original log and JUnit record is kept. The first reference also retains an [incomplete setup record](known-reference-1/setup-incomplete.json). The held-out evaluator initially rejected the empty data directory created by the staff Dockerfile. We verified that the directory was empty and the starter files matched staff, then reran only that battery.

The [calibration decision](../../experiments/calibration-plan.md) was written before scoring a new team app. During quiet scoring, generation stopped and the evaluator ran one app at a time. No application or original checker was edited to improve its score. The [quiet protocol](quiet-protocol.json) gives the decision rule, and [the first batch summary](quiet-first-summary.json) records the observed reference and the known defect.

The [final batch summary](quiet-final-summary.json) includes the closing reference run.
