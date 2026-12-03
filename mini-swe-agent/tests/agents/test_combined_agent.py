"""Offline integration tests for history compression and live submission feedback."""
import json
import shlex
import sys
from pathlib import Path

import pytest

from minisweagent.agents.brian_coach import AREAS, DETAIL_AREAS, DETAIL_COMMAND, PROBE_COMMAND, BudgetCoach, probe_findings
from minisweagent.agents.context_manager import ContextManager
from minisweagent.agents.default import DefaultAgent
from minisweagent.agents.interactive import InteractiveAgent
from minisweagent.environments.local import LocalEnvironment
from minisweagent.models.test_models import DeterministicModel, make_output


SUBMIT = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
INSPECT = "cat /spec/roles/checks/check_roles_core.sh"


class Model(DeterministicModel):
    def __init__(self, commands, cost=0.01):
        outputs = [make_output("THOUGHT: check one step.\nMEMORY: use the fixture workspace\n"
                               f"```mswea_bash_command\n{cmd}\n```", [{"command": cmd}], cost=cost) for cmd in commands]
        super().__init__(outputs=outputs)
        self.views = []

    def query(self, messages, **kwargs):
        self.views.append([dict(m) for m in messages])
        return super().query(messages, **kwargs)


class Shell(LocalEnvironment):
    """Route only the two fixed in-container commands to real, bounded local fixture programs."""
    def __init__(self, root):
        super().__init__(cwd=str(root))
        self.commands = []
        self.probes = {}
        for command, areas, tag in [(PROBE_COMMAND, AREAS, "coach-probe"), (DETAIL_COMMAND, DETAIL_AREAS, "contract-detail")]:
            script = root / (tag + ".py")
            script.write_text(
                "from pathlib import Path\n"
                f"areas={areas!r}\ntag={tag!r}\n"
                "fail = {'paging'} if tag == 'contract-detail' and not Path('repaired').exists() else set()\n"
                "for area in areas: print(f'[{tag}] {\"FAIL\" if area in fail else \"PASS\"} {area}: fixture result')\n"
                "print(f'[{tag}] {len(areas)-len(fail)}/{len(areas)}')\nraise SystemExit(bool(fail))\n"
            )
            self.probes[command] = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"

    def execute(self, action, **kwargs):
        self.commands.append(action["command"])
        return super().execute(action | {"command": self.probes.get(action["command"], action["command"])}, **kwargs)


def build(root, cls, commands, compression, enabled, *, map_enabled=False, details=True, cost=0.01, limit=3):
    spec = root / "spec"
    spec.mkdir()
    if enabled:
        (spec / "budget-coach.enabled").touch()
    if map_enabled:
        (spec / "contract_map.py").touch()
    if details:
        (spec / "coach_contracts.py").touch()
    extra = dict(mode="yolo", confirm_exit=False) if cls is InteractiveAgent else {}
    agent = cls(
        Model(commands, cost), Shell(root), **extra, system_template="system", instance_template="{{task}}",
        context_compression=compression, keep_recent_turns=2, mid_turns=1,
        compact_threshold_tokens=1, min_turns_between_compactions=1,
        context_watch_dir=str(root), output_path=root / "trace.json", cost_limit=limit,
    )
    agent.PROBE_MARK = str(root / ".ctx-mark")
    agent.brian_coach = BudgetCoach.from_spec(spec)
    return agent


@pytest.mark.parametrize(("cls",), [(DefaultAgent,), (InteractiveAgent,)])
def test_combined_review_survives_compaction_and_allows_repair(tmp_path, cls):
    cmds = [SUBMIT, INSPECT, *(f"echo filler-{i}" for i in range(16)), "touch repaired", SUBMIT]
    agent = build(tmp_path, cls, cmds, True, True, map_enabled=True)
    assert agent.run("build")["exit_status"] == "Submitted"
    reviews = [m["extra"] for m in agent.messages if m.get("extra", {}).get("budget_coach_review")]
    assert [e["release_submission"] for e in reviews] == [False, True]
    assert reviews[0]["probe_findings"] == [] and reviews[0]["detail_findings"] == ["paging"]
    assert reviews[0]["review_findings"] == ["paging"] and reviews[1]["detail_findings"] == []
    assert agent.env.commands.count(PROBE_COMMAND) == agent.env.commands.count(DETAIL_COMMAND) == 2
    assert INSPECT not in agent.env.commands and any(m.get("extra", {}).get("budget_coach_blocked_check_read")
                                                     for m in agent.messages)
    assert agent.ctx.n_compactions > 1
    memories = [m["content"] for v in agent.model.views for m in v if m["content"].startswith("<memory>")]
    assert any("paging" in m and "checker source inspection was blocked" in m and "Phase" in m
               and "use the fixture workspace" in m for m in memories)
    assert any("contract_map.py" in m.get("content", "") for v in agent.model.views for m in v)
    assert not any("/spec/step.sh" in m["content"] for m in agent.messages if m.get("extra", {}).get("budget_coach_phase"))
    assert json.loads((tmp_path / "trace.json").read_text())["info"]["context_stats"]["enabled"] is True


@pytest.mark.parametrize(("compression", "enabled"), [(False, False), (True, False), (False, True)])
def test_single_and_control_activation(tmp_path, compression, enabled):
    agent = build(tmp_path, DefaultAgent, [*(f"echo {i}" for i in range(14)), SUBMIT], compression, enabled, details=False)
    assert agent.run("build")["exit_status"] == "Submitted"
    assert bool(agent.ctx.n_compactions) == compression
    assert agent.env.commands.count(PROBE_COMMAND) == int(enabled) and DETAIL_COMMAND not in agent.env.commands
    phases = [m for m in agent.messages if m.get("extra", {}).get("budget_coach_phase")]
    assert bool(phases) == enabled
    assert all("contract_map.py" not in m["content"] and "/spec/step.sh" not in m["content"] for m in phases)


def test_call_reminders_do_not_mask_real_budget_reserve(tmp_path):
    agent = build(tmp_path, DefaultAgent, ["echo 1", "echo 2", "echo 3", "echo forbidden"], True, True, cost=1, limit=2.7)
    assert agent.run()["exit_status"] == "LimitsExceeded"
    assert not any("forbidden" in cmd for cmd in agent.env.commands)
    assert sum(bool(m.get("extra", {}).get("budget_coach_reserve")) for m in agent.messages) == 1


def test_detail_checker_requires_consistent_complete_output():
    full = "\n".join(f"[contract-detail] PASS {key}: ok" for key in DETAIL_AREAS) + "\n[contract-detail] 5/5"
    assert probe_findings({"output": full, "returncode": 0}, DETAIL_AREAS, "contract-detail") == (True, ())
    for bad in ({"output": full, "returncode": 1}, {"output": full.split("\n", 1)[1], "returncode": 0},
                {"output": full.replace("pins:", "paging:"), "returncode": 0}):
        assert not probe_findings(bad, DETAIL_AREAS, "contract-detail")[0]


def test_compaction_cannot_recover_hidden_stdout():
    raw = "a"*5000 + "\nFAIL protected-sentinel\n" + "b"*5000
    shown = "<output_head>" + raw[:5000] + "</output_head><elided_chars>25</elided_chars><output_tail>" + raw[-5000:] + "</output_tail>"
    messages = [{"role": "system", "content":"sys"}, {"role":"user","content":"task"},
                make_output("run", [{"command":"pytest"}]),
                {"role":"user","content":shown,"extra":{"raw_output":raw,"returncode":1}}]
    for i in range(6):
        messages.extend([make_output("next", [{"command": f"echo {i}"}]), {"role":"user","content":str(i)}])
    messages[-2]["extra"]["response"] = {"usage": {"prompt_tokens": 5000}}
    manager = ContextManager(keep_recent_turns=1, mid_turns=1, compact_threshold_tokens=1, min_turns_between_compactions=1)
    view, compacted = manager.build_view(messages)
    assert compacted and "protected-sentinel" not in json.dumps(view)
    assert "protected-sentinel" in messages[3]["extra"]["raw_output"]
