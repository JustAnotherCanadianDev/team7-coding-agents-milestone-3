# Reproduce the saved-app scores

The primary score is the number of Shreya’s 272 Run 5.3 rules the archived app passes. The second battery exercises 22 end-to-end behaviors using a separate test module, including the four Milestone 0 boot conditions. Each battery starts the saved app in a fresh disposable container. Neither score below is a staff hidden-test grade.

## Run the checks

Start Docker and run from the repository root. Use a fresh checkout with the empty staff starting app in the course build context.

```bash
bash tasks/slack-clone-course/course-staff-files/final_task/environment/build_milestone.sh 3
python3 evaluation/score.py tasks/slack-clone-course/jobs/JOB --image slack-clone-course --out /tmp/team7-rescore-JOB
```

Replace `JOB` with an actual job folder from the report. The output directory and repo-checkout paths must be accessible to the Docker daemon. On a remote Docker context or Colima, run the command on the Docker host with the same checkout mounted at the same absolute path. Use Python 3.11 or later. Rescoring uses no model calls. For a single battery add `--suite rules` or `--suite held-out`. If no image is supplied, the evaluator builds a clean evaluation image from the course Dockerfile before its run-specific COPY steps. The app archive is fingerprinted before and after both batteries. The independent pytest suite also preserves its complete JUnit XML alongside the concise JSON.

## What the scores count

- **272 rules.** The driver invokes the unmodified published `tools/rescore.sh` against `spec-copies/5.3`. It restarts the app between each of 24 original checks and combines their reported assertions over A (76), B (66), C (56), D (21) and E (53). The scoring script sets the copied start script’s executable bit. The receipt separately reports the archived executable bit. `score.json` reconciles each step, component and total with the raw output in `rescore.log`.
- **22 held-out checks.** `test_contract.py` uses real HTTP, WebSocket, IRC and Chromium flows. The evaluator installs the app’s declared dependencies, disconnects external networking, runs the unmodified launcher, records startup and runs the entire suite in order. The four M0 checks require healthy primary service, correct node identity, invalid WebSocket-token rejection with a working valid-token control, and surviving nodes after a real isolated node-1 termination. It reports all 22 outcomes plus the M0/component subtotals in `held-out.json`. The held-out and coach tests cover some of the same public contract.
- **Missing measurements.** A missing per-step result earns zero passes for the missing assertions and remains marked in the primary receipt. A failed, skipped or blocked held-out case earns zero, with its case status and diagnostic. A Docker, driver, dependency-install or test-collection failure yields an incomplete measurement for the affected battery. A recorded zero for a completed battery and an incomplete measurement have different meanings. Workload-sensitive performance or browser checks can vary across machines. The timing breakdown separates rules explicitly marked unreached from unreported role rules after a recorded deadline. The latter also count as unreported. Do not add the two totals.
