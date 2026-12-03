# Implementation files

All paths below are relative to the repository root. The [freeze manifest](final-freeze.json) gives the hashes for the final condition, including protected staff files. [Replay](REPLAY.md) explains how to run it from a clean checkout.

| Location | Purpose |
| --- | --- |
| `mini-swe-agent/src/minisweagent/agents/default.py` | Selects the view sent to the model and hooks the coach into the standard action loop. |
| `mini-swe-agent/src/minisweagent/agents/interactive.py` | Uses the same model-facing conversation in the interactive agent. |
| `mini-swe-agent/src/minisweagent/agents/context_manager.py` | Compacts older turns, retains selected observations and notes, and writes compaction diagnostics. |
| `mini-swe-agent/src/minisweagent/agents/brian_coach.py` | Sends phase and budget reminders, bounds submit-time reviews, and handles the supported checker-source reads. |
| `tasks/slack-clone-course/course-staff-files/final_task/agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml` | Enables compression and its memory instructions. The official model and pricing configuration are preserved. |
| [Active spec directory](../tasks/slack-clone-course/course-staff-files/final_task/environment/milestone-specs/milestone-3-specs/) | Contains the agent-facing `README.md`, the map (`contract_map.py`, `contracts.txt`), and the coach (`budget-coach.enabled`, `coach_probe.py`, `coach_contracts.py`). |
| `tools/configure_final.py`, `experiments/config/`, `experiments/guides/` | Export the exact input spec and configuration for an experimental condition without altering the active files. |
| `tools/replay_final.sh`, `tools/check_final_replay.py`, `dev.env` | Verify frozen inputs, accept a locally supplied key and invoke the original course launcher. No real key is distributed. |
| `tools/replay_5_3.sh`, `tools/replay_5_3.py`, `experiments/5.3-freeze.json` | Verify and replay Run 5.3 + compression + map + coach in a separate clean directory. |
| `evaluation/`, `experiments/runs/`, `spec-copies/team-final/`, `tasks/slack-clone-course/jobs/` | Hold offline evaluators, per-run inputs, score receipts and complete generated apps and trajectories. The external evaluators are absent from the primary agent environment. |

The [course assignment](../STAFF-M3.md) and [experiment plan](plan.md) explain the allowed changes and condition definitions. Earlier specs, apps and logs from Shreya's public project remain under their original paths where practical. The original active Run 5.3 files are also retained in `spec-copies/5.3/`.
