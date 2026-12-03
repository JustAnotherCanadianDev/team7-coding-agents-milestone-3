#!/bin/bash
# Verify the frozen final condition, then start one run with the staff launcher.
set +x
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
usage() {
    printf '%s\n' 'Usage: ./tools/replay_final.sh [--check]' \
        '  --check   Check the frozen files and empty app offline. No credential needed.' \
        '  no args   Start one paid run using the unchanged course launcher.'
}
fail() { printf '%s\n' "$*" >&2; exit 1; }
if [ "$#" -gt 1 ]; then usage >&2; exit 2; fi
case "${1:-}" in
    --check) exec python3 "$here/check_final_replay.py" ;;
    -h|--help) usage; exit 0 ;;
    '') ;;
    *) usage >&2; exit 2 ;;
esac

python3 "$here/check_final_replay.py"
# Keep every caller-supplied executable on PATH except a broken bash, if one is present.
if ! (bash -c ':' >/dev/null 2>&1) 2>/dev/null; then
    shell_dir="$(mktemp -d "${TMPDIR:-/tmp}/team7-replay.XXXXXXXX")"
    trap 'rm -f "$shell_dir/bash"; rmdir "$shell_dir"' EXIT
    ln -s /bin/bash "$shell_dir/bash"
    export PATH="$shell_dir:$PATH"
fi
command -v uv >/dev/null || fail 'Install uv and put it on PATH before running a trial.'
command -v docker >/dev/null || fail 'Install Docker before running a trial.'
docker info --format '{{.ServerVersion}}' >/dev/null 2>&1 || fail 'Start the Docker engine before running a trial.'
[ -f "$root/dev.env" ] || fail 'The course launcher needs the supplied dev.env template.'
# The official runner sources this file. Check the effective key without exporting it to a file.
has_key() { (set +u; . "$root/dev.env" && [ -n "${OPENAI_API_KEY:-}" ]) >/dev/null 2>&1; }
if ! has_key; then
    [ -t 0 ] || fail 'Export OPENAI_API_KEY in this session or run the command in a terminal for a hidden prompt.'
    IFS= read -r -s -p 'Course OpenAI API key (hidden): ' OPENAI_API_KEY || fail 'No key entered.'
    printf '\n' >&2
    export OPENAI_API_KEY
    has_key || fail 'The course runner could not read the key. Check the dev.env template.'
fi

python3 "$here/check_final_replay.py" --prepare >/dev/null
cd "$root/tasks/slack-clone-course/student-files"
# Harbor 0.20.0 defaults to one attempt. Spelling it out keeps the staff launcher's
# argument array nonempty under set -u on the Bash 3.2 shipped with macOS.
./run_student_openai.sh 3 --n-attempts 1
