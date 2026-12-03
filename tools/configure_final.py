"""Export one reproducible experimental condition without changing the active submission."""

import argparse
from pathlib import Path
import shutil
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/slack-clone-course/course-staff-files/final_task"
ACTIVE = TASK / "environment/milestone-specs/milestone-3-specs"
CONFIG = TASK / "agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml"
GUIDES = ROOT / "experiments/guides"
# Compression, map, live coach, legacy Run 5.3 base.
CONDITIONS = {
    "B":     (False, False, False, False),
    "C":     (True,  False, False, False),
    "M":     (False, True,  False, False),
    "H":     (False, False, True,  False),
    "V":     (False, True,  True,  False),
    "A":     (True,  True,  True,  False),
    "M2A":   (True,  True,  True,  True),
    "M2C":   (True,  False, False, True),
    "M2V":   (False, True,  True,  True),
    "M2B":   (False, False, False, True),
}
MAP_FILES = ("contract_map.py", "contracts.txt")
COACH_FILES = ("coach_probe.py", "coach_contracts.py", "budget-coach.enabled")


def guide(map_on, coach_on):
    blocks = ["# Milestone 3", "Read /spec/README.md first. Treat /spec as read-only and write your own app in /app."]
    if map_on:
        blocks.append((GUIDES / "map.md").read_text().strip())
    if coach_on:
        blocks.append((GUIDES / "coach.md").read_text().strip())
    return "\n\n".join(blocks) + "\n"


def export(setting, destination):
    compression, map_on, coach_on, old_base = CONDITIONS[setting]
    if destination.exists():
        raise ValueError(f"Output path already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "condition"
        spec = staged / "spec"
        spec.mkdir(parents=True)
        config = CONFIG.read_bytes()
        on = b"  context_compression: true\n"
        if config.count(on) != 1:
            raise ValueError("Expected the final active config to enable compression exactly once.")
        if setting == "B":
            config = (ROOT / "experiments/config/staff-openai.yaml").read_bytes()
        elif not compression:
            config = config.replace(on, b"  context_compression: false\n")
        (staged / "agent-config.yaml").write_bytes(config)
        if old_base:
            shutil.copytree(ROOT / "spec-copies/5.3", spec, dirs_exist_ok=True)
        if map_on or coach_on:
            text = guide(map_on, coach_on)
            if old_base:
                (spec / "team-guide.md").write_text(text)
                base = (spec / "README.md").read_bytes()
                pointer = b"Read /spec/team-guide.md. Do not read the source of the checks.\n"
                (spec / "README.md").write_bytes(base.rstrip(b"\n") + b"\n\n" + pointer)
            else:
                (spec / "README.md").write_text(text)
        for filename in (MAP_FILES if map_on else ()) + (COACH_FILES if coach_on else ()):
            shutil.copy2(ACTIVE / filename, spec / filename)
        staged.rename(destination)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("setting",choices=CONDITIONS)
    parser.add_argument("destination",type=Path)
    args=parser.parse_args()
    export(args.setting,args.destination.resolve())
