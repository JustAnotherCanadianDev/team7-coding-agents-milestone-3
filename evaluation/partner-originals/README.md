# Shreya’s original Milestone 3 apps

Shreya’s December 2 experiment generated two apps with context compression and her Milestone 2 Run 5.3 specification. Her saved public test logs show **272/272 for each app**. The table identifies the two counted builds in her [run manifest](../../m3-runs.tsv). Her earlier practice build is excluded.

| Repeat | Original job | Original model cost | Historical public score |
| --- | --- | ---: | --- |
| 1 | [2026-12-02__15-03-48](../../tasks/slack-clone-course/jobs/2026-12-02__15-03-48) | $1.9664 | [272/272](../../rescore/m3/m2imp1_r1.log) |
| 2 | [2026-12-02__15-34-42](../../tasks/slack-clone-course/jobs/2026-12-02__15-34-42) | $1.5804 | [272/272](../../rescore/m3/m2imp1_r2.log) |

The comparison restarts each saved app on the same isolated evaluator used for the December 3 experiment. It runs the 272 public rules and the separate 22 behavioral checks, including four boot checks. It uses no model calls. Each repeat has its own raw public log, JUnit file, structured results and hash receipt. The comparison preserves timing failures. Historical and replay scores may differ on the same app.

The December 3 **M2C** condition generated two new apps with the merged agent runtime, compression enabled and the coach inactive. Those runs belong to the new experiment. The two original apps above stay separate from every new condition mean.

Run from the repository root to verify the old scores, recompute both replay totals from their raw records and print the comparison.

```bash
python3 evaluation/partner-originals/reconcile.py
```

Add `--sources-only` to verify the December 2 records without any replay output. Neither verification command starts Docker or calls a model.
