# Coding Agents | Milestone 3

Team 7 · Shreya Amalapurapu (sa4342) and Brian He (bh2981)

We tested whether a coding agent could build a more complete Slack clone if it had a way to remember earlier work, spot missing features, and check whether those features worked before it stopped.

Shreya built [compression and selective memory](https://github.com/ShreyaAmalapurapu/Coding-Agents-Milestone-3/tree/d1b76b23ce8d70de3a6d7be704fc0ee7bb3a9f8a) so the agent could keep recent actions, notes, and test results without rereading its entire conversation. Brian built the [map and coach](https://github.com/JustAnotherCanadianDev/milestone-3/tree/15213ee8707a2b035f976872d0e9e67c4190a79a). The map scans the code for required API routes and browser controls. The coach tests the running app when the agent tries to finish. In one build, the browser test timed out when it tried to open a thread. The agent fixed the click handler to use the selected message’s ID, then passed the same test.

## What we found

Without the Run 5.3 materials from Milestone 2, the baseline agent averaged **30.5/272** on the public checks and **8.5/22** on our independent checks. With compression, map, and coach together, it averaged **113/272** and **16/22** across two builds. Our [report](report.md) also compares each change on its own.

We then kept the step-by-step instructions and tests from Run 5.3 and measured what the map and coach added to compression. Each run started with an empty app.

| Configuration | Public checks (two builds) | Independent checks (two builds) | Mean cost per build |
| --- | --- | --- | --- |
| Run 5.3 + compression | 269/272, 225/272 | 22/22, 20/22 | $1.90 |
| Run 5.3 + map + coach [(Dec 2)](https://github.com/JustAnotherCanadianDev/milestone-3/blob/15213ee8707a2b035f976872d0e9e67c4190a79a/rescore/map-coach/README.md#fresh-builds-on-shreyas-run-53) | 252/272, 272/272 | Not measured | $2.53 |
| Run 5.3 + compression + map + coach | **271/272, 271/272** | 21/22, 21/22 | $2.19 |

The second compression-only build reached the 50-minute limit. Adding the map and coach gave us a more consistent public score in these two runs. Both configurations averaged 21/22 on the independent checks.

## Reproducing our runs

From the repository root, use `--check` to verify the inputs offline. To generate a new app, start Docker and run the command in the last column with `uv` installed and a course OpenAI key available. Generating an app uses course credits.

| Setup | Verify inputs | Generate an app |
| --- | --- | --- |
| Required comparison with all three changes, without Run 5.3 | `./tools/replay_final.sh --check` | `./tools/replay_final.sh` |
| Run 5.3 + compression + map + coach | `./tools/replay_5_3.sh --check` | `./tools/replay_5_3.sh` |

[Report](report.md) · [Presentation](presentation.html) · [Run index and saved evidence](experiments/run-index.json) · [Replay instructions](experiments/REPLAY.md)
