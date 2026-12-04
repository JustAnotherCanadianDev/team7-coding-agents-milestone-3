# Independent checks for the December 2 map and coach builds

Both saved apps came from Brian’s December 2 Run 5.3 + map + coach experiment with compression disabled. We verified their original file hashes and executable permissions against the published run manifest, then ran the frozen 22-check suite on each app in a fresh course container on December 4. Generation costs and public scores come from the original runs. [December 2 evidence](https://github.com/JustAnotherCanadianDev/milestone-3/blob/15213ee8707a2b035f976872d0e9e67c4190a79a/rescore/map-coach/README.md#fresh-builds-on-shreyas-run-53) · [Original run manifest](https://github.com/JustAnotherCanadianDev/milestone-3/blob/15213ee8707a2b035f976872d0e9e67c4190a79a/rescore/map-coach/fresh-runs.json)

| Build | Original public score | Independent score | Startup | Case evidence |
| --- | --- | --- | --- | --- |
| 1 | 252/272 | [21/22](build-1/held-out.json) | 4/4 | [JUnit](build-1/held-out.junit.xml) |
| 2 | 272/272 | [21/22](build-2/held-out.json) | 4/4 | [JUnit](build-2/held-out.junit.xml) |

The startup checks are four of the 22 independent checks. Full app, evaluator image and test-module fingerprints are in [the summary](summary.json). The original job folders are in the December 2 run-evidence archive, SHA-256 `f21ea4f7569846c7b943f297ffd7b10b66d219dba423cccc1d39702fd39e9284`.

From the team repo root, verify the JSON and JUnit counts with `python3 evaluation/results-historical-map-coach/reconcile.py`. To repeat the tests on the frozen evaluator image, run the following commands with that image loaded in Docker.

```sh
IMAGE=sha256:83d655844ea08553abafda46bfc88b1c4d735281191166f13ad6a07d75970c74
JOBS=brian-map-coach-run-evidence/tasks/slack-clone-course/jobs
python3 evaluation/score.py "$JOBS"/2026-12-02__19-35-53-shreya-final-1 --suite held-out --image "$IMAGE" --out /tmp/team7-map-coach-build-1
python3 evaluation/score.py "$JOBS"/2026-12-02__19-35-53-shreya-final-2 --suite held-out --image "$IMAGE" --out /tmp/team7-map-coach-build-2
```
