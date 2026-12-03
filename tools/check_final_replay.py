"""Check the exact inputs that the staff runner sees for condition A."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASK = Path("tasks/slack-clone-course")
FINAL = TASK / "course-staff-files/final_task"
ENV = FINAL / "environment"
SPEC = ENV / "milestone-specs/milestone-3-specs"
AGENTS = Path("mini-swe-agent/src/minisweagent/agents")
LINK = "../course-staff-files/final_task/environment/milestone-specs/milestone-3-specs"
RUNNERS = [
    TASK / "student-files/run_student_openai.sh",
    TASK / "run_end_to_end.sh",
    TASK / "run_milestone_with_other_args_set.sh",
]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify(prepare=False):
    freeze = json.loads((ROOT / "experiments/final-freeze.json").read_text())
    require(freeze["format_version"] == 1 and freeze["condition"] == "A"
            and freeze["empty_starting_app"] is True, "Expected the frozen final condition A.")
    files = freeze["files"]
    required = RUNNERS + [
        Path("mini_swe_agent_local.py"), FINAL / "task.toml", FINAL / "instruction.md",
        ENV / "Dockerfile", ENV / "timer.sh",
        FINAL / "agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml",
    ]
    required += [AGENTS / name for name in ("brian_coach.py", "context_manager.py", "default.py", "interactive.py")]
    required += [SPEC / name for name in ("README.md", "budget-coach.enabled", "coach_contracts.py",
                                          "coach_probe.py", "contract_map.py", "contracts.txt")]
    for name in required:
        require(name.as_posix() in files, f"Missing manifest entry for {name}")
    for name, expected in files.items():
        rel = Path(name)
        path = ROOT / rel
        require(not rel.is_absolute() and ".." not in rel.parts and path.resolve() == path and path.is_file(),
                f"Missing or unexpected file at {name}")
        require(hashlib.sha256(path.read_bytes()).hexdigest() == expected, f"Checksum mismatch for {name}")
    for path in RUNNERS:
        require(os.access(ROOT / path, os.X_OK), f"Missing execute permission on {path}")

    spec = ROOT / SPEC
    entries = {}
    for p in sorted(spec.rglob("*")):
        name = p.relative_to(spec).as_posix()
        if p.is_symlink():
            raise ValueError(f"Unexpected symbolic link in the final spec at {name}")
        if p.is_dir():
            entries[name] = ["dir"]
        else:
            expected = files.get((SPEC / name).as_posix())
            require(expected is not None, f"Unlisted final spec file {name}")
            entries[name] = ["file", expected, bool(p.stat().st_mode & 0o111)]
    spec_hash = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
    require(spec_hash == freeze["spec_sha256"], "Final spec tree or permissions differ from the experiment.")

    app = ROOT / ENV / "app"
    require(app.is_dir() and app.resolve() == app, f"Missing real starting directory {ENV}/app")
    for p in app.iterdir():
        require(p.name == ".gitkeep" and not p.is_symlink() and p.is_file() and p.stat().st_size == 0,
                f"Starting app contains {p.name}. Use a fresh checkout. No files were removed.")
    build_link = ROOT / ENV / "spec"
    require(not build_link.exists() or build_link.is_symlink(),
            f"Refusing to replace a real path at {ENV}/spec. Use a fresh checkout.")
    student = ROOT / TASK / "student-files/spec"
    require(student.parent.resolve() == student.parent, "Unexpected symlink in the student-files path.")
    require(not student.exists() or student.is_symlink(),
            "student-files/spec is a real file or directory. Use a fresh checkout.")
    current = os.readlink(student) if student.is_symlink() else None
    known = {LINK.replace("milestone-3-specs", f"milestone-{n}-specs") for n in (0, 1, 2, 3)}
    require(current is None or current in known,
            "student-files/spec points somewhere unexpected. Use a fresh checkout.")
    if current != LINK:
        if prepare:
            if current is not None:
                student.unlink()
            student.symlink_to(LINK)
        else:
            print("The live replay will set the student-files/spec link to milestone 3.")
    print(f"Verified condition A, {len(files)} frozen files and an empty starting app.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", help="Set the student spec link if required.")
    try:
        verify(parser.parse_args().prepare)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"Replay check failed: {error}", file=sys.stderr)
        sys.exit(1)
