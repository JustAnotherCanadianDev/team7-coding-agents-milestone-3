"""Offline replay of the context manager over a saved trajectory (no API calls).

Simulates what the agent would have sent at each request if `context_compression` had been on,
and reports full vs. sent context size. Usage:
    uv run python tools/context_replay.py <job folder or trajectory.json> [--threshold 40000] [--keep 10]
        [--mid 40] [--gap 10] [--dump view.json]
"""
import argparse
import glob
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mini-swe-agent" / "src"))
from minisweagent.agents.context_manager import ContextManager, _chars  # noqa: E402

CHARS_PER_TOKEN = 3.8  # measured on run 5.3 r2: 620K chars ~ 164K prompt tokens


def load(path: str) -> list[dict]:
    p = Path(path)
    if p.is_dir():
        p = Path(glob.glob(f"{p}/**/agent/mini-swe-agent.trajectory.json", recursive=True)[0])
    return json.loads(p.read_text())["messages"]


def replay(messages: list[dict], cm: ContextManager) -> dict:
    # Real usage reflects the *uncompressed* prompt; drop it so the manager uses its own estimate.
    msgs = [
        {**m, "extra": {k: v for k, v in m.get("extra", {}).items() if k != "response"}} if m.get("role") == "assistant" else m
        for m in messages
    ]
    rows, view = [], []
    for i, m in enumerate(msgs):
        if m.get("role") != "assistant":
            continue
        view, compacted = cm.build_view(msgs[:i])
        rows.append((_chars(msgs[:i]), _chars(view), compacted))
    full = sum(r[0] for r in rows)
    sent = sum(r[1] for r in rows)
    return {
        "requests": len(rows),
        "compactions": cm.n_compactions,
        "full_prompt_tokens_est": int(full / CHARS_PER_TOKEN),
        "sent_prompt_tokens_est": int(sent / CHARS_PER_TOKEN),
        "reduction_pct": round(100 * (1 - sent / full), 1) if full else 0.0,
        "max_full_tokens_est": int(max(r[0] for r in rows) / CHARS_PER_TOKEN),
        "max_sent_tokens_est": int(max(r[1] for r in rows) / CHARS_PER_TOKEN),
        "input_cost_full_usd": round(full / CHARS_PER_TOKEN * 0.22e-6, 3),
        "input_cost_sent_usd": round(sent / CHARS_PER_TOKEN * 0.22e-6, 3),
        "last_compaction_rules_chars": cm.last_rule_chars,
        "_last_view": view,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--threshold", type=int, default=30000)
    ap.add_argument("--keep", type=int, default=10)
    ap.add_argument("--mid", type=int, default=25)
    ap.add_argument("--gap", type=int, default=10)
    ap.add_argument("--dump", help="write the final simulated view to this file")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    for path in a.paths:
        cm = ContextManager(
            keep_recent_turns=a.keep, mid_turns=a.mid, compact_threshold_tokens=a.threshold, min_turns_between_compactions=a.gap
        )
        r = replay(load(path), cm)
        view = r.pop("_last_view")
        rules = r.pop("last_compaction_rules_chars")
        print(f"{Path(path).name:28} " + " ".join(f"{k}={v}" for k, v in r.items()))
        if a.verbose:
            print("  last compaction, chars removed per rule:", json.dumps(rules))
        if a.dump:
            Path(a.dump).write_text(json.dumps(view, indent=1))


if __name__ == "__main__":
    main()
