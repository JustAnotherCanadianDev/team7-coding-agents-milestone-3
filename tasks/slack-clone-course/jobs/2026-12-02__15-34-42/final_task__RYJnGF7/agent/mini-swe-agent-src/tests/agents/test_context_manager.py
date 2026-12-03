import json

import pytest

from minisweagent.agents.context_manager import (
    ContextManager,
    check_key,
    compress_assistant,
    compress_output,
    is_read_only,
    read_paths,
    write_paths,
)
from minisweagent.agents.default import DefaultAgent
from minisweagent.agents.interactive import InteractiveAgent
from minisweagent.environments.local import LocalEnvironment
from minisweagent.models.test_models import DeterministicModel, make_output

SYSTEM = {"role": "system", "content": "sys"}
INSTANCE = {"role": "user", "content": "task"}


def asst(cmd: str, thought: str = "THOUGHT: working.", prompt_tokens: int = 100_000) -> dict:
    return {
        "role": "assistant",
        "content": f"{thought}\n\n```mswea_bash_command\n{cmd}\n```",
        "extra": {"actions": [{"command": cmd}], "response": {"usage": {"prompt_tokens": prompt_tokens}}},
    }


def obs(out: str, rc: int = 0, changed: tuple = ()) -> dict:
    return {
        "role": "user",
        "content": f"<returncode>{rc}</returncode>\n<output>\n{out}</output>",
        "extra": {"raw_output": out, "returncode": rc, "changed_files": list(changed)},
    }


def history(*turns: tuple) -> list[dict]:
    msgs = [SYSTEM, INSTANCE]
    for t in turns:
        msgs += [asst(t[0]), obs(*t[1:])]
    return msgs


def filler(n: int) -> list[tuple]:
    return [(f"echo filler {i}", f"filler {i}") for i in range(n)]


def small_cm(**kw) -> ContextManager:
    return ContextManager(
        **{"keep_recent_turns": 2, "mid_turns": 50, "compact_threshold_tokens": 10, "min_turns_between_compactions": 1} | kw
    )


@pytest.mark.parametrize(
    ("cmd", "read_only", "reads", "writes"),
    [
        ("nl -ba /app/server.py | sed -n '90,245p'", True, {"/app/server.py"}, set()),
        ("cat /spec/README.md && cat app/a.js", True, {"/spec/README.md", "/app/app/a.js"}, set()),
        ("cat > /app/server.py <<'PY'\nx => y.id > z.q\nPY\nchmod +x /app/server.py", False, set(), {"/app/server.py"}),
        ("python3 - <<'PY'\np='/app/server.py';s=open(p).read()\nopen(p,'w').write(s)\nPY", False, set(), {"/app/server.py"}),
        ("sed -i 's/a/b/' /app/static/app.js && bash /spec/step.sh", False, set(), {"/app/static/app.js"}),
        ("grep -n foo /app/x.py 2>/dev/null", False, set(), set()),
    ],
)
def test_command_classifier(cmd, read_only, reads, writes):
    assert (is_read_only(cmd), read_paths(cmd, "/app") if read_only else set(), write_paths(cmd, "/app")) == (
        read_only,
        reads,
        writes,
    )


def test_check_key_finds_check_inside_edit_script():
    cmd = "python3 - <<'PY'\np='/app/s.py'\nPY\nbash /spec/restart.sh && bash /spec/step.sh 23"
    assert (check_key(cmd), check_key("ls /app"), check_key("cd /app && pytest -q tests")) == (
        "bash /spec/step.sh 23",
        "",
        "pytest -q tests",
    )


def test_compress_output_keeps_errors_head_tail_and_collapses_repeats():
    lines = ["start"] + [f"noise line {i}" for i in range(200)] + ["Traceback (most recent call last):", "ValueError: bad id"]
    lines += [f"more noise {i}" for i in range(200)] + ["npm WARN deprecated"] * 50 + ["RESULT: 3 passed, 1 failed", "end"]
    out = compress_output("\n".join(lines), max_chars=1500)
    assert len(out) < 4000
    assert all(s in out for s in ("start", "ValueError: bad id", "RESULT: 3 passed, 1 failed", "end", "(×50)", "lines omitted"))
    assert "noise line 100" not in out
    assert compress_output("short\nshort\nshort") == "short  (×3)"


def test_compress_assistant_elides_long_heredoc_and_keeps_memory_notes():
    body = "\n".join(f"line {i}" for i in range(100))
    content = f"THOUGHT: {'x' * 600}\nMEMORY: routes live in do_POST\n\n```mswea_bash_command\ncat > /app/a.py <<'EOF'\n{body}\nEOF\n```"
    out = compress_assistant(content, 7)
    assert out.startswith("[step 7] THOUGHT:")
    assert "MEMORY: routes live in do_POST" in out
    assert "line 50" not in out and "97 more lines elided" in out and out.rstrip().endswith("EOF\n```")


def test_stale_reads_are_invalidated_and_duplicates_removed():
    msgs = history(
        ("cat /app/a.py", "def old(): pass\n" * 200),
        ("echo hi", "hi"),
        ("echo hi", "hi"),
        ("sed -i 's/old/new/' /app/a.py", "", 0, ("/app/a.py",)),
        *filler(3),
    )
    cm = small_cm()
    view, compacted = cm.build_view(msgs)
    text = json.dumps(view)
    assert compacted and cm.n_compactions == 1
    assert "[stale: contents of /app/a.py as of step 1 removed" in text and "def old()" not in text
    assert "[same command and output as step 3" in text
    assert "/app/a.py: 4" in view[-5]["content"]  # memory block lists the modification
    assert view[-4:] == [{k: v for k, v in m.items() if k != "extra"} for m in msgs[-4:]]  # recent turns verbatim


def test_spec_readme_and_latest_check_are_pinned_and_unresolved_errors_reported():
    readme = "# Spec README\n" + "important rule\n" * 400
    msgs = history(
        ("cat /spec/README.md", readme),
        ("bash /spec/step.sh", "FAIL 2 thing broke\nRESULT: 1 passed, 1 failed", 1),
        *filler(40),
    )
    view, _ = small_cm(mid_turns=5).build_view(msgs)
    texts = [m["content"] for m in view]
    assert any(readme in t for t in texts)  # verbatim, even though it is older than mid_turns
    assert any("<context_summary>" in t for t in texts)
    memory = next(t for t in texts if t.startswith("<memory>"))
    assert "`bash /spec/step.sh` rc=1: FAIL 2 thing broke" in memory
    assert "RESULT: 1 passed, 1 failed" in memory


def test_read_only_command_with_nonzero_exit_is_not_an_unresolved_error():
    msgs = history(*filler(10), ("grep -n missing /app/server.py", "", 1), ("python3 -c 'raise ValueError(1)'", "ValueError: 1", 1), *filler(2))
    view, _ = small_cm().build_view(msgs)
    memory = next(m["content"] for m in view if m["content"].startswith("<memory>"))
    assert "grep -n missing" not in memory and "ValueError: 1" in memory


def test_format_errors_are_dropped_from_old_history():
    msgs = history(("echo a", "a"))
    msgs.append({"role": "user", "content": "Format error: 2 blocks", "extra": {"interrupt_type": "FormatError"}})
    msgs += history(*filler(4))[2:]
    view, _ = small_cm().build_view(msgs)
    assert "Format error" not in json.dumps(view)


def test_view_is_append_only_between_compactions():
    cm = small_cm(keep_recent_turns=3, min_turns_between_compactions=5)
    msgs = history(*filler(30))
    prev, n_compactions = None, 0
    for end in range(4, len(msgs) + 1, 2):
        view, compacted = cm.build_view(msgs[:end])
        n_compactions += compacted
        if prev is not None and not compacted:
            assert view[: len(prev)] == prev
        prev = view
    assert n_compactions >= 3


def test_no_compaction_below_threshold():
    msgs = history(*filler(30))
    view, compacted = small_cm(compact_threshold_tokens=10**9).build_view(msgs)
    assert not compacted and view == [{k: v for k, v in m.items() if k != "extra"} for m in msgs]


class RecordingModel(DeterministicModel):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.seen: list[list[dict]] = []

    def query(self, messages, **kwargs):
        self.seen.append(messages)
        return super().query(messages, **kwargs)


def run_agent(tmp_path, enabled: bool, agent_class: type = DefaultAgent) -> tuple[DefaultAgent, RecordingModel]:
    model = RecordingModel(
        outputs=[
            make_output("write", [{"command": f"echo hi > {tmp_path}/w/a.txt"}]),
            make_output("read", [{"command": f"cat {tmp_path}/w/a.txt"}]),
            make_output("done", [{"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}]),
        ]
    )
    (tmp_path / "w").mkdir(exist_ok=True)
    extra = {"mode": "yolo", "confirm_exit": False} if agent_class is InteractiveAgent else {}
    agent = agent_class(
        **extra,
        model=model,
        env=LocalEnvironment(),
        system_template="sys",
        instance_template="{{task}}",
        context_compression=enabled,
        context_watch_dir=str(tmp_path / "w"),
        output_path=tmp_path / "traj.json",
    )
    agent.PROBE_MARK = str(tmp_path / "mark")
    agent.run("task")
    return agent, model


@pytest.mark.parametrize(("agent_class",), [(DefaultAgent,), (InteractiveAgent,)])
def test_agent_with_compression_probes_changed_files_and_logs(tmp_path, agent_class):
    agent, model = run_agent(tmp_path, enabled=True, agent_class=agent_class)
    observations = [m for m in agent.messages if "raw_output" in m.get("extra", {})]
    assert observations[0]["extra"]["changed_files"] == [f"{tmp_path}/w/a.txt"]
    assert observations[1]["extra"]["changed_files"] == []
    assert len(model.seen) == 3 and all("extra" not in m for m in model.seen[-1])
    assert len((tmp_path / "context_log.jsonl").read_text().splitlines()) == 3
    assert json.loads((tmp_path / "traj.json").read_text())["info"]["context_stats"]["enabled"] is True


def test_agent_without_compression_sends_full_transcript(tmp_path):
    agent, model = run_agent(tmp_path, enabled=False)
    assert model.seen[-1] is agent.messages
    assert not (tmp_path / "context_log.jsonl").exists()
    assert all("changed_files" not in m.get("extra", {}) for m in agent.messages)
