"""Rebuild and verify Shreya's 5.3 spec with the full team agent in a private directory."""

import argparse
import getpass
import hashlib
import json
import mmap
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from configure_final import ACTIVE, COACH_FILES, MAP_FILES, export

ROOT = Path(__file__).resolve().parents[1]
TASK = Path("tasks/slack-clone-course")
FINAL = TASK / "course-staff-files/final_task"
ENV = FINAL / "environment"
SPEC = ENV / "milestone-specs/milestone-3-specs"
CFG = FINAL / "agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml"
STUDENT = TASK / "student-files"
LAUNCH = STUDENT / "run_student_openai.sh"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def children(path):
    for p in sorted(path.rglob("*")):
        require(not p.is_symlink() and (p.is_dir() or p.is_file()), f"Unexpected file type at {p}")
        yield p.relative_to(path).as_posix(), p


def stage(dest):
    manifest = json.loads((ROOT / "experiments/5.3-freeze.json").read_bytes())
    require(manifest["format_version"] == 1 and manifest["condition"] == "M2A"
            and manifest["reference_run"] == "M2A-1", "Expected the M2A-1 freeze.")
    specs = manifest["spec_files"]
    base = ROOT / "spec-copies/5.3"
    require(base.resolve() == base and base.is_dir(), "The original 5.3 spec must be a real directory.")
    base_files = {name for name, p in children(base) if p.is_file()}
    require(base_files == set(specs) - {*MAP_FILES, *COACH_FILES, "team-guide.md"},
            "The original 5.3 folder contains missing or extra files.")
    for name in (*MAP_FILES, *COACH_FILES):
        p = ACTIVE / name
        require(p.resolve() == p and p.is_file() and digest(p.read_bytes()) == specs[name],
                f"The integrated tool {name} differs from M2A-1.")
    # Copy only named runtime inputs. Never copy an existing checkout, jobs directory or dev.env.
    for name, expected in manifest["runtime_files"].items():
        rel = Path(name)
        source = ROOT / rel
        require(not rel.is_absolute() and ".." not in rel.parts and source.resolve() == source and source.is_file(),
                f"Unexpected package path {name}")
        data = source.read_bytes()
        require(digest(data) == expected, f"Runtime checksum mismatch for {name}")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)

    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        generated = Path(tmp) / "condition"
        export("M2A", generated)
        config = (generated / "agent-config.yaml").read_bytes()
        require(digest(config) == manifest["config_sha256"] and config == (dest / CFG).read_bytes(),
                "The generated config differs from M2A-1.")
        spec = generated / "spec"
        files = {}
        tree = {}
        for name, p in children(spec):
            if p.is_dir():
                tree[name] = ["dir"]
            else:
                files[name] = digest(p.read_bytes())
                tree[name] = ["file", files[name], bool(p.stat().st_mode & 0o111)]
        require(files == specs and digest(json.dumps(tree, sort_keys=True).encode()) == manifest["spec_sha256"],
                "The generated 5.3 spec contents or permissions differ from M2A-1.")
        (dest / SPEC).parent.mkdir(parents=True, exist_ok=True)
        spec.rename(dest / SPEC)

    app = dest / ENV / "app"
    app.mkdir()
    (app / ".gitkeep").touch()
    link = dest / STUDENT / "spec"
    link.symlink_to(os.path.relpath(dest / SPEC, link.parent))
    (dest / "dev.env").write_text('OPENAI_API_KEY="${OPENAI_API_KEY:-}"\n')
    for script in (LAUNCH, TASK / "run_end_to_end.sh", TASK / "run_milestone_with_other_args_set.sh"):
        require(os.access(dest / script, os.X_OK), f"Missing execute permission on {script}")
    print(f"Verified M2A-1 inputs: {len(files)} spec files, {len(manifest['runtime_files'])} runtime files,"
          " and an empty starting app.", flush=True)


def redact_jobs(jobs, key):
    # Preserve trial evidence except literal occurrences of the supplied key in any generated file.
    if not jobs.is_dir() or jobs.is_symlink():
        return
    for p in jobs.rglob("*"):
        if p.is_symlink() or not p.is_file() or p.stat().st_size < len(key):
            continue
        with p.open("rb") as src, mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if data.find(key) < 0:
                continue
            with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as copy:
                start = 0
                while True:
                    hit = data.find(key, start)
                    end = len(data) if hit < 0 else hit
                    while start < end:
                        stop = min(start + (1 << 20), end)
                        copy.write(data[start:stop])
                        start = stop
                    if hit < 0:
                        break
                    copy.write(b"[redacted]")
                    start = hit + len(key)
            os.chmod(copy.name, p.stat().st_mode & 0o777)
        os.replace(copy.name, p)


def live(output):
    parent = (ROOT.parent if output is None else output.parent.resolve())
    require(parent.is_dir() and parent != ROOT and ROOT not in parent.parents,
            "Choose an existing parent directory outside the release checkout.")
    if output is not None:
        require(output.name not in ("", ".", "..") and not os.path.lexists(parent / output.name),
                "The output path must be new. Existing files will not be changed.")
    require(shutil.which("uv") is not None, "Install uv before starting a paid run.")
    require(shutil.which("docker") is not None and subprocess.run(
        ["docker", "info", "--format", "{{.ServerVersion}}"], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL).returncode == 0, "Start Docker before starting a paid run.")
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        require(sys.stdin.isatty(), "Export OPENAI_API_KEY or use a terminal for the hidden key prompt.")
        key = getpass.getpass("Course OpenAI key (hidden): ")
    require(len(key) >= 16 and not any(c in key for c in "\r\n\x00"), "Expected a full, single-line course OpenAI key.")
    if output is None:
        dest = Path(tempfile.mkdtemp(prefix="team7-5.3-replay-", dir=parent))
    else:
        dest = parent / output.name
        dest.mkdir(mode=0o700)
    print(f"Private replay directory: {dest}", flush=True)
    stage(dest)
    env = dict(os.environ, OPENAI_API_KEY=key, PYTHONPATH=str(dest),
               UV_PROJECT_ENVIRONMENT=str(dest / ".venv"), HARBOR_TELEMETRY="0", DO_NOT_TRACK="1")
    jobs = dest / TASK / "jobs"
    print(f"New trial and app snapshot: {jobs}", flush=True)
    secret = key.encode()
    with tempfile.TemporaryDirectory() as tmp:
        # Some macOS installations have a broken Homebrew bash. The staff scripts also work with /bin/bash.
        if not shutil.which("bash") or subprocess.run(
                ["bash", "-c", ":"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            (Path(tmp) / "bash").symlink_to("/bin/bash")
            env["PATH"] = tmp + os.pathsep + env.get("PATH", os.defpath)
        try:
            with subprocess.Popen([str(dest / LAUNCH), "3", "--n-attempts", "1"],
                                  cwd=dest / STUDENT, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
                for line in proc.stdout:
                    sys.stdout.buffer.write(line.replace(secret, b"[redacted]"))
                    sys.stdout.buffer.flush()
                return proc.wait()
        finally:
            redact_jobs(jobs, secret)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Verify in a temporary directory without starting a trial.")
    group.add_argument("--output", type=Path, help="New private directory outside the release for one paid trial.")
    args = parser.parse_args()
    if args.check:
        with tempfile.TemporaryDirectory() as tmp:
            stage(Path(tmp))
        return 0
    return live(args.output)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"5.3 replay failed: {exc}", file=sys.stderr)
        sys.exit(1)
