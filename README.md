# Team 7 | Coding Agents Milestone 3

Shreya Amalapurapu (sa4342) and Brian He (bh2981)

[Read the report](report.md) · [View the presentation](presentation.html) · [Inspect the run index](experiments/run-index.json) · [Read the staff assignment](STAFF-M3.md)

This repository contains the team submission. It combines [Shreya’s context compression and selective memory](https://github.com/ShreyaAmalapurapu/Coding-Agents-Milestone-3/tree/d1b76b23ce8d70de3a6d7be704fc0ee7bb3a9f8a) with [Brian’s contract map and live submission coach](https://github.com/JustAnotherCanadianDev/milestone-3/tree/15213ee8707a2b035f976872d0e9e67c4190a79a). Each build starts with the course’s empty app. Staff can reproduce the all-improvements condition with the published course task, model and limits.

## Head-to-head results

Each configuration built two fresh apps. Both used the original Run 5.3 instructions and tests.

| Configuration | Public tests, out of 272 | Independent checks, out of 22 | Mean model cost per build |
| --- | --- | --- | --- |
| Run 5.3 + compression | 269 and 225 | 22 and 20 | $1.90 |
| **Run 5.3 + compression + map + coach** | **271 and 271** | **21 and 21** | **$2.19** |

The second compression-only run reached the 50-minute deadline. Both configurations averaged 21/22 on the independent checks. The full merge came within one public check of Shreya’s previously recorded 272/272, with the same score on both repeats. See [the full report](report.md) for the required no-5.3 comparison, limitations and original logs.

## Choose which setup to replay

| Purpose | Offline input check | Generate one new app |
| --- | --- | --- |
| Staff's required experiment, baseline plus all three new mechanisms | `./tools/replay_final.sh --check` | `./tools/replay_final.sh` |
| Full team integration, Shreya's Run 5.3 foundation with compression, map and coach | `./tools/replay_5_3.sh --check` | `./tools/replay_5_3.sh` |

The second command pair preserves Shreya's staged instructions and checks. Its live launcher creates a fresh private working directory and leaves the primary setup untouched. Both setups add the same three new mechanisms. See [the report](report.md) for the measured comparison against Shreya's compression-only 5.3 configuration.

## Run the required primary configuration

From the repository root, run the offline input check first.

```sh
./tools/replay_final.sh --check
```

With Docker running, `uv` installed and a course OpenAI key available, generate one fresh app.

```sh
./tools/replay_final.sh
```

The second command makes paid calls through the course model. [Replay instructions](experiments/REPLAY.md) explain the key prompt, output path and prerequisites. [The final spec](tasks/slack-clone-course/course-staff-files/final_task/environment/milestone-specs/milestone-3-specs/README.md) is what the agent reads. The required primary comparison uses the new improvements. Separate experiments add the earlier Milestone 2 Run 5.3 materials.

## Inspect a result

1. Find a run in [the report](report.md) or [the run index](experiments/run-index.json).
2. Open its [saved job](tasks/slack-clone-course/jobs/), which contains the trajectory, result and generated app. Its [spec and model configuration](spec-copies/team-final/) record the inputs.
3. Compare the [evaluation outputs](evaluation/results/) with the [evaluation method](evaluation/README.md). The public and held-out checks are local measurements. Staff grade a fresh run with their own tests.

The [experiment plan](experiments/plan.md) records the settings chosen before scoring. The [original Milestone 2 report](report-m2.md) and [Shreya’s individual Milestone 3 results](https://github.com/ShreyaAmalapurapu/Coding-Agents-Milestone-3/blob/d1b76b23ce8d70de3a6d7be704fc0ee7bb3a9f8a/README.md) give the earlier work its own context. The older root logs, score tables and spec snapshots are retained for provenance.
