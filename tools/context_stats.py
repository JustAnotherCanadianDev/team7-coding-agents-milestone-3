"""Context/efficiency metrics for Improvement 1, per run. Works on any trajectory (baseline runs too).

    python3 tools/context_stats.py <job folder> [<job folder> ...]  [--json out.json]

Per run: requests, prompt/completion tokens (from the provider's usage), cost, actions, redundant reads
(re-reading a file that has not changed since the last read), repeated identical commands, context
removed by compression, MEMORY: notes written, re-reads after a [stale] marker, and failing checks at submit.
"""
import argparse
import glob
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mini-swe-agent" / "src"))
from minisweagent.agents.context_manager import (  # noqa: E402
    MEMORY_NOTE,
    check_key,
    is_failing,
    is_read_only,
    modification_steps,
    read_paths,
    split_turns,
)


def run_stats(job: Path) -> dict:
    traj = Path(glob.glob(f"{job}/**/agent/mini-swe-agent.trajectory.json", recursive=True)[0])
    data = json.loads(traj.read_text())
    msgs = data["messages"]
    turns = [t for t in split_turns(msgs) if t.assistant]
    usage = [(m.get("extra", {}).get("response") or {}).get("usage") or {} for m in msgs if m.get("role") == "assistant"]
    prompt = [u.get("prompt_tokens", 0) for u in usage]
    mods = modification_steps(turns, "/app")

    redundant_reads, last_read = 0, {}
    for t in turns:
        if not is_read_only(t.command):
            continue
        for p in read_paths(t.command, "/app"):
            prev = last_read.get(p)
            if prev is not None and not any(prev < s <= t.step for s in mods.get(p, [])):
                redundant_reads += 1
            last_read[p] = t.step
    cmds = [re.sub(r"\s+", " ", t.command.strip()) for t in turns]
    repeated = len(cmds) - len(set(cmds))

    latest_check = {}
    for t in turns:
        if check_key(t.command):
            latest_check[check_key(t.command)] = t
    failing_at_end = sorted(k for k, t in latest_check.items() if is_failing(t) and "curl" not in k)

    agent_dir = traj.parent
    log = agent_dir / "context_log.jsonl"
    log_rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    full = sum(r["full_chars"] for r in log_rows)
    sent = sum(r["sent_chars"] for r in log_rows)
    snaps = sorted((agent_dir / "context_snapshots").glob("*.json")) if (agent_dir / "context_snapshots").exists() else []
    notes = sum(len(MEMORY_NOTE.findall(t.assistant["content"] or "")) for t in turns)
    stale_rereads = 0
    for snap in snaps:
        view = json.loads(snap.read_text())["view"]
        n_calls = json.loads(snap.read_text())["n_calls"]
        stale = set(re.findall(r"\[stale: contents of (\S+) as of step", json.dumps(view)))
        later = [t for t in turns if t.step >= n_calls][:10]
        stale_rereads += sum(1 for t in later if is_read_only(t.command) and read_paths(t.command, "/app") & stale)
    result = json.loads((agent_dir.parent / "result.json").read_text()) if (agent_dir.parent / "result.json").exists() else {}
    return {
        "job": job.name,
        "exit": data["info"].get("exit_status"),
        "requests": len(prompt),
        "actions": len(turns),
        "prompt_tokens": sum(prompt),
        "avg_prompt_tokens": round(sum(prompt) / len(prompt)) if prompt else 0,
        "max_prompt_tokens": max(prompt, default=0),
        "completion_tokens": sum(u.get("completion_tokens", 0) for u in usage),
        "cached_tokens": sum((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0 for u in usage),
        "cost_usd": round(data["info"].get("model_stats", {}).get("instance_cost", 0.0), 4),
        "agent_sec": _duration(result),
        "redundant_reads": redundant_reads,
        "repeated_commands": repeated,
        "compactions": len(snaps),
        "context_removed_pct": round(100 * (1 - sent / full), 1) if full else 0.0,
        "memory_notes": notes,
        "rereads_after_stale": stale_rereads,
        "failing_checks_at_end": len(failing_at_end),
        "failing_checks": failing_at_end,
    }


def _duration(result: dict) -> int | None:
    from datetime import datetime

    ae = result.get("agent_execution") or {}
    try:
        return int((datetime.fromisoformat(ae["finished_at"]) - datetime.fromisoformat(ae["started_at"])).total_seconds())
    except (KeyError, TypeError, ValueError):
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("jobs", nargs="+")
    ap.add_argument("--json")
    a = ap.parse_args()
    rows = [run_stats(Path(j)) for j in a.jobs]
    cols = [k for k in rows[0] if k != "failing_checks"]
    print("\t".join(cols))
    for r in rows:
        print("\t".join(str(r[c]) for c in cols))
    if a.json:
        Path(a.json).write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()
