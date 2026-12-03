"""Run the same held-out checks against one archived job in a disposable container."""

import argparse
import ast
import hashlib
import json
from pathlib import Path
import subprocess
import shutil
import tempfile
from uuid import uuid4
from xml.etree import ElementTree


HERE = Path(__file__).resolve().parent
REPO = HERE.parent
ENVIRONMENT = REPO / "tasks/slack-clone-course/course-staff-files/final_task/environment"


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def execute(*args, timeout=180, check=True, input_text=None):
    result = subprocess.run(args, input=input_text, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} exited {result.returncode}\n{result.stdout[-2500:]}")
    return result


def course_image():
    # Use the exact course environment up to the three run-specific COPY operations.
    staff = (ENVIRONMENT / "Dockerfile").read_text()
    build, separator, _ = staff.partition("\nCOPY spec /spec\n")
    if not separator:
        raise ValueError("cannot locate the staff Dockerfile's spec-copy boundary")
    build += '\nCMD ["sleep", "infinity"]\n'
    tag = "milestone3-evaluation:" + hashlib.sha256(build.encode()).hexdigest()[:16]
    if execute("docker", "image", "inspect", tag, check=False).returncode:
        with tempfile.TemporaryDirectory() as context:
            execute("docker", "build", "--tag", tag, "-f", "-", context, timeout=1800, input_text=build)
    return tag


def expected_tests():
    definitions = ast.parse((HERE / "test_contract.py").read_text()).body
    return [d.name for d in definitions if isinstance(d, ast.FunctionDef) and d.name.startswith("test_")]


def record_xml(file, expected):
    records = {}
    for case in ElementTree.parse(file).iter("testcase"):
        name = case.attrib["name"]
        if name in records:
            raise ValueError(f"duplicate case {name}")
        row = {"name": name, "component": name.split("_")[1], "status": "pass"}
        for element in case:
            if element.tag in ("failure", "error", "skipped"):
                row.update(status={"failure": "fail", "error": "error", "skipped": "skipped"}[element.tag],
                           detail=element.get("message", element.tag).splitlines()[0][:350])
                break
        records[name] = row
    if set(records) != set(expected):
        raise ValueError(f"test inventory changed: expected {len(expected)}, found {len(records)}")
    return [records[name] for name in expected]


def evaluate(job, report, *, image=None, junit_path=None):
    apps = sorted(job.glob("*/artifacts/app"))
    if len(apps) != 1 or not apps[0].is_dir():
        raise ValueError(f"expected exactly one trial with artifacts/app in {job}, found {len(apps)}")
    app = apps[0]
    report["trial"] = app.parent.parent.name
    report["test_contract_sha256"] = digest(HERE / "test_contract.py")
    expected = expected_tests()
    image = image or course_image()
    report["image"] = image
    report["image_id"] = execute("docker", "image", "inspect", "--format", "{{.Id}}", image).stdout.strip()
    name = "m3-eval-" + uuid4().hex[:18]
    # The image contains no app. Only the test module is mounted; the artifact is copied.
    execute("docker", "create", "--name", name, "--init", "--mount",
            f"type=bind,source={HERE / 'test_contract.py'},target=/evaluation/test_contract.py,readonly",
            image, "sleep", "infinity")
    try:
        execute("docker", "start", name)
        # The staff Dockerfile creates the empty data directory before it copies the starter files.
        check_starter = (
            "from pathlib import Path; import hashlib,sys; root=Path('/app'); "
            "names={p.name for p in root.iterdir()}; "
            "good=names<={'.gitkeep','data','timer.sh'} and all(not p.is_symlink() for p in root.iterdir()); "
            "data=root/'data'; marker=root/'.gitkeep'; timer=root/'timer.sh'; "
            "good=good and ('data' not in names or data.is_dir() and not any(data.iterdir())); "
            "good=good and ('.gitkeep' not in names or marker.is_file() and marker.stat().st_size==0); "
            "good=good and ('timer.sh' not in names or timer.is_file() and hashlib.sha256(timer.read_bytes()).hexdigest()==sys.argv[1]); "
            "sys.exit(0 if good else 1)"
        )
        original = execute("docker", "exec", name, "python3", "-c", check_starter,
                           digest(ENVIRONMENT / "timer.sh"), check=False)
        if original.returncode:
            raise ValueError("evaluation image must have an empty app or only the verified staff starter files")
        execute("docker", "cp", str(app) + "/.", name + ":/app", timeout=300)
        requirements = app / "requirements.txt"
        report["requirements"] = "absent"
        if requirements.is_file():
            report["requirements"] = digest(requirements)
            install = execute("docker", "exec", name, "/opt/venv/bin/pip", "install",
                              "--disable-pip-version-check", "-r", "/app/requirements.txt",
                              timeout=360, check=False)
            if install.returncode:
                raise RuntimeError("declared dependency installation failed; inspect package and network errors\n"
                                   + install.stdout[-2500:])
        execute("docker", "network", "disconnect", "bridge", name)
        # Use the submitted launcher's executable bit, shebang, and normal course PATH.
        execute("docker", "exec", "-d", name, "/bin/sh", "-c",
                "echo $$ >/tmp/eval-launcher.pid; exec /app/start.sh >/tmp/eval-start.log 2>&1")
        wait = (
            "import http.client,time\n"
            "end=time.monotonic()+35\n"
            "while time.monotonic()<end:\n"
            " try:\n"
            "  for port in (8000,8001,8002):\n"
            "   c=http.client.HTTPConnection('127.0.0.1',port,timeout=.5); c.request('GET','/api/health'); "
            "c.getresponse().read(); c.close()\n"
            "  print('ready'); break\n"
            " except (OSError,http.client.HTTPException): time.sleep(.25)\n"
        )
        report["all_nodes_answered_at_start"] = "ready" in execute("docker", "exec", name, "/opt/test-venv/bin/python", "-c", wait, timeout=45).stdout
        with tempfile.TemporaryDirectory() as temp:
            result = execute("docker", "exec", name, "/opt/test-venv/bin/python", "-m", "pytest", "-q",
                             "-p", "no:cacheprovider", "--timeout=75", "--tb=line",
                             "--junitxml=/tmp/eval-tests.xml", "/evaluation/test_contract.py",
                             timeout=420, check=False)
            if result.returncode not in (0, 1):
                raise RuntimeError("test runner failed\n" + result.stdout[-2500:])
            xml = Path(temp) / "tests.xml"
            execute("docker", "cp", name + ":/tmp/eval-tests.xml", str(xml))
            report["checks"] = record_xml(xml, expected)
            if junit_path is not None:
                shutil.copy2(xml, junit_path)
                report["raw_junit"] = Path(junit_path).name
        report["launcher_alive_at_end"] = execute("docker", "exec", name, "sh", "-c",
                    'read -r pid </tmp/eval-launcher.pid && kill -0 "$pid"', check=False).returncode == 0
        if not report["launcher_alive_at_end"]:
            report["launcher_diagnostic"] = execute("docker", "exec", name, "tail", "-c",
                                                    "1200", "/tmp/eval-start.log", check=False).stdout
        components = {}
        for row in report["checks"]:
            group = components.setdefault(row["component"], {"passed": 0, "total": 0})
            group["total"] += 1
            group["passed"] += row["status"] == "pass"
        report["components"] = components
        report["passed"] = sum(c["passed"] for c in components.values())
        report["total"] = len(expected)
        report["status"] = "measured"
    finally:
        execute("docker", "rm", "-f", name, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", type=Path, help="course job directory containing one trial")
    parser.add_argument("--output", type=Path, help="default: evaluation/results/<job>.json")
    args = parser.parse_args()
    destination = args.output or HERE / "results" / (args.job.name + ".json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    job = args.job.expanduser().resolve()
    report = {"job": job.name, "status": "incomplete"}
    try:
        evaluate(job, report)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report["error"] = str(error)
    with tempfile.NamedTemporaryFile("w", dir=destination.parent, delete=False) as tmp:
        json.dump(report, tmp, indent=2)
        tmp.write("\n")
    Path(tmp.name).replace(destination)
    if report["status"] != "measured":
        print(report["error"])
        return 2
    print(f"{job.name}: {report['passed']}/{report['total']}; {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
