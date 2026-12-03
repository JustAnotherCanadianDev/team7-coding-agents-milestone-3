# Coding Agents — Milestone 3: Dynamic Context Compression & Selective Memory

COMS W4995 milestone 3, **Improvement 1**. This repo builds on my milestone 2 work. The course's
milestone 2 handout is kept in [`COURSE-README.md`](COURSE-README.md), and my milestone 2 report is in
[`report-m2.md`](report-m2.md).

**Result in one line:** with the same milestone 2 specs (Run 5.3), adding Improvement 1 kept a
**perfect 272/272 score on components A–E in both repeats**, and **cut the cost by about half**
($1.97 / $1.58 vs $4.18 / $3.06) by roughly halving the prompt the model sees on every call.

---

## 1. The problem

mini-swe-agent's `DefaultAgent.query()` sends the **entire transcript** to the model on every call.
In milestone 2 (Run 5.3 r2), the agent made 145 calls using **13.5M prompt tokens and only 64K
completion tokens**: 99.5% of the tokens were input. The prompt grew from 8K to 164K tokens over the
run, and most of it was dead weight:

- file bodies the agent wrote with heredocs, re-sent on every later call;
- `cat`/`nl` reads of files that had since been edited (stale content);
- the same command run again with identical output;
- long npm/pip/test logs where only a few error lines matter;
- old format-error exchanges.

The course tracks cost with a flat per-token input price (no cache discount), so input size
directly drives the reported cost. Runs 5.1 and 5.2 hit the $5 limit.

## 2. What I built

All changes are deterministic Python inside mini-swe-agent. There are **no extra LLM calls and no
extra models**. The full transcript (`self.messages`) is unchanged and saved as before; only the
**view sent to the model** is compressed.

### Files

| File | What it does |
|---|---|
| [`mini-swe-agent/src/minisweagent/agents/context_manager.py`](mini-swe-agent/src/minisweagent/agents/context_manager.py) | **New.** The context manager: turn model, command classifier, compression rules, memory block, compaction logic |
| [`mini-swe-agent/src/minisweagent/agents/default.py`](mini-swe-agent/src/minisweagent/agents/default.py) | Config flags, a file-change probe after each action, `query()` sends the compressed view, per-call logging, `info.context_stats` in the trajectory |
| [`mini-swe-agent/src/minisweagent/agents/interactive.py`](mini-swe-agent/src/minisweagent/agents/interactive.py) | Same probe hook in `InteractiveAgent.execute_actions` (this is the class Harbor runs) |
| [`mini-swe-agent/tests/agents/test_context_manager.py`](mini-swe-agent/tests/agents/test_context_manager.py) | **New.** 18 tests (classifier, each rule, pins, the append-only prefix, end-to-end with both agent classes) |
| [`…/agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml`](tasks/slack-clone-course/course-staff-files/final_task/agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml) | `context_compression: true`, plus a short prompt section rendered only when the flag is on |
| [`tools/context_replay.py`](tools/context_replay.py) | Offline replay of the compression over any saved trajectory (no API calls) |
| [`tools/context_stats.py`](tools/context_stats.py) | Per-run efficiency metrics, which work on baseline trajectories too |
| [`tools/run_m3.sh`](tools/run_m3.sh), [`tools/rescore_m3.sh`](tools/rescore_m3.sh) | Run the ablation settings one at a time; rescore the built app with the frozen A–E checks |

### How it works

**Compaction events, not per-call rewriting.** OpenAI caches prompt prefixes. If the history were
rebuilt on every call, that cache would break. Instead, the manager only **compacts** when the last
call's prompt exceeds **30K tokens**, and at least 10 turns have passed since the last compaction.
Between compactions the view is append-only, so the cached prefix still matches. A unit test guards
this.

At each compaction the view is rebuilt as:

```
[system] [task] [<context_summary> one line per ancient turn] [mid turns, compressed]
[<memory> block] [last 10 turns, verbatim] ...new turns appended until the next compaction
```

| Tier | Turns | Treatment |
|---|---|---|
| Recent | last 10 | verbatim |
| Mid | the 25 before that | compressed with the rules below |
| Ancient | older | a one-line summary each (command, return code, first error) |

**Rules applied to older turns:**

| Rule | Effect |
|---|---|
| Stale invalidation | A read of a file that changed later becomes `[stale: contents of P as of step i removed — modified at step j; re-read if needed]` |
| Deduplication | A repeated command with identical output becomes `[same command and output as step k]` |
| Output compression | A long output keeps its head, its tail, and the error/test lines with context; repeated lines collapse to `(×N)` |
| Heredoc elision | A long file body the agent wrote is cut to a few lines; the file is on disk |
| Format-error drop | Old rejected replies and their correction prompts are removed |
| Pins | `/spec/README.md` is never compressed; the latest output of each check command (`step.sh`, pytest, …) is kept |

**Ground-truth file tracking.** Regexes miss writes made by scripts, so after every action the agent
runs one cheap probe:

```
find /app ( -name node_modules -o -name .git -o -name __pycache__ ) -prune -o -type f -newer MARK -print; touch MARK
```

It records `changed_files` in the observation's `extra`, which the model never sees. Stale
invalidation uses this.

**Selective memory.** At each compaction the manager rebuilds a `<memory>` block with:
- the files modified (with step numbers);
- the latest result of each check (pass/fail counts and the first failing line);
- unresolved errors (non-read-only commands whose last run still failed);
- any `MEMORY: <note>` lines the agent wrote in its THOUGHT. The prompt tells it about this channel.

**Logging.** Each call appends full-vs-sent sizes to `agent/context_log.jsonl`. Each compaction
saves the exact view the model saw to `agent/context_snapshots/compaction_NNN.json`, so transcripts
can be checked for lost recall.

**The ablation is one flag.** `context_compression: false` (the default) sends `self.messages`
unchanged and renders the original prompt byte-for-byte.

## 3. Results

**Setup.** I used the milestone 2 Run 5.3 specs (`spec-copies/5.3`) as `/spec`, with Improvement 1 on
and 2 repeats. I compare against the two milestone 2 Run 5.3 repeats, which used the same specs
without Improvement 1. The model and settings are the same: `gpt-5.6-luna`, no reasoning. Both sides
were scored with the same frozen A–E checks (`tools/rescore_m3.sh`) on the built app.

### Correctness: rules passed / total

| Component | M2 Run 5.3 r1 | M2 Run 5.3 r2 | **M2 + Imp 1 r1** | **M2 + Imp 1 r2** |
|---|---|---|---|---|
| A (roles, invitations) | 76/76 | 76/76 | **76/76** | **76/76** |
| B (channels, history) | 66/66 | 66/66 | **66/66** | **66/66** |
| C (features on messages) | 56/56 | 56/56 | **56/56** | **56/56** |
| D (cluster robustness) | 21/21 | 21/21 | **21/21** | **21/21** |
| E (IRC, web UI, edits) | 41/53 | 53/53 | **53/53** | **53/53** |
| **Total** | 260/272 | 272/272 | **272/272** | **272/272** |

### Efficiency (from `tools/context_stats.py`, saved in `rescore/m3/context_stats.json`)

| Metric | M2 5.3 r1 | M2 5.3 r2 | **Imp 1 r1** | **Imp 1 r2** |
|---|---|---|---|---|
| Cost (tracked) | $4.18 | $3.06 | **$1.97** | **$1.58** |
| Prompt tokens, total | 18.5M | 13.5M | **8.5M** | **6.8M** |
| Prompt tokens, avg per call | 103K | 93K | **52K** | **46K** |
| Prompt tokens, max | 195K | 164K | **79K** | **65K** |
| Completion tokens | 84K | 64K | 74K | 61K |
| Actions | 179 | 145 | 162 | 148 |
| Agent time | 27.0 min | 20.8 min | 27.4 min | 20.6 min |
| Redundant reads (unchanged file re-read) | 8 | 1 | 0 | 4 |
| Repeated identical commands | 11 | 4 | 3 | 8 |
| Failing checks at submit | 2 | 0 | 0 | 0 |
| Compactions | — | — | 15 | 13 |
| Context removed | — | — | 55.0% | 50.6% |
| Re-reads after a `[stale]` marker | — | — | 5 | 10 |
| `MEMORY:` notes written | — | — | 0 | 0 |
| Cached share of input | 99% | 99% | 89% | 89% |

### Takeaways

- **No correctness cost.** Both repeats scored 272/272. With full context, one of the two milestone 2
  repeats lost 12 rules in E and submitted with 2 checks still failing.
- **About half the cost.** The average fell from $3.62 to $1.77 (−51%), for about the same number of
  actions and the same wall-clock time. The peak prompt fell from 164–195K to 65–79K tokens.
- **Stable across repeats.** The two repeats removed 51% and 55% of the context.
- **The agent used the markers.** It re-read files after `[stale]` markers (5 and 10 times) instead of
  acting on old content.

### Caveats

- **Not a pure A/B test.** The milestone 2 runs are from an earlier date and had a $5 cost cap; the
  new runs had $3. Neither side hit the cap.
- **Small sample:** only 2 repeats per side.
- **`MEMORY:` notes went unused.** The agent wrote none, so all the memory benefit came from the
  automatic parts of the block (files modified, checks, errors).
- **The real bill falls less than the tracked cost.** Each compaction rewrites the prefix, so the
  cached share of input fell from about 99% to 89%. The course's tracked cost has no cache discount,
  so it shows the full saving.
- **A practice run** (`2026-12-02__14-40-13`, $0.27) found a memory-block bug: a `grep` that found
  nothing was listed as an "unresolved error". I fixed it and froze the code before the counted runs.
  The practice run is logged in `m3-runs.tsv` but not counted.

## 4. Reproducing

```bash
# unit tests
cd mini-swe-agent && uv run pytest -q tests/agents/test_context_manager.py && cd ..

# offline: what compression would have done to a milestone 2 run (no API calls)
python3 tools/context_replay.py tasks/slack-clone-course/jobs/2026-11-13__03-27-49

# live runs: one at a time, logged to m3-runs.tsv (needs Docker and an OpenAI key in dev.env)
bash tools/run_m3.sh m2imp1:1 m2imp1:2        # also: base:N (no specs, flag off), imp1:N (no specs, flag on)
bash tools/rescore_m3.sh                       # writes rescore/m3/<setting>_r<rep>.log
python3 tools/context_stats.py tasks/slack-clone-course/jobs/<job> ... --json rescore/m3/context_stats.json
```

| Where | What |
|---|---|
| `m3-runs.tsv` | the run log (setting, repeat, job folder, cost) |
| `spec-copies/m3/<setting>/` | the exact `/spec` and agent config used for each setting |
| `spec-copies/m3/FROZEN.sha256` | checksums of the frozen agent code, checked before every run |
| `rescore/m3/` | per-run A–E scores and stats |
| `tasks/slack-clone-course/jobs/2026-12-02__15-03-48`, `…__15-34-42` | full trajectories, context logs and compaction snapshots |

## 5. Next steps

- Baseline and Improvement 1 runs with an **empty `/spec`** (the course's required ablation settings).
- Improvement 2, and the "all improvements" setting.
- Getting the agent to actually write `MEMORY:` notes, for example by asking for one each time it
  passes a check.
