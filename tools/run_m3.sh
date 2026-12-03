#!/usr/bin/env bash
# Milestone 3 runs, one at a time, in the order given:
#
#   nohup caffeinate -i bash tools/run_m3.sh imp1:1 base:1 base:2 imp1:2 >> m3-runs.out 2>&1 &
#   touch m3-runs.stop     # stop cleanly after the run in progress
#
# Settings: base   = baseline (empty /spec, context_compression false)
#           imp1   = Improvement 1 only (empty /spec, context_compression true)
#           m2imp1 = milestone 2 Run 5.3 specs (spec-copies/5.3) + Improvement 1 (context_compression true)
# milestone-3-specs/ is filled from the setting's spec source before each run (and left as the last one).
# For each run: sets the flag in the agent config, saves that run's /spec and agent config to
# spec-copies/m3/<setting>/, runs ./run_student_openai.sh 3, and appends to m3-runs.tsv
# (setting, repeat, job folder, cost, start, end, note). Runs already logged are skipped.
# At the end the flag is set back to true (the final "All improvements" setup).
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
JOBS="$ROOT/tasks/slack-clone-course/jobs"
SPEC="$ROOT/tasks/slack-clone-course/course-staff-files/final_task/environment/milestone-specs/milestone-3-specs"
CFG="$ROOT/tasks/slack-clone-course/course-staff-files/final_task/agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml"
LOG="$ROOT/m3-runs.tsv"
CHEAP=0.10
[ -f "$LOG" ] || printf 'setting\trepeat\tjob_folder\tcost_usd\tstarted\tfinished\tnote\n' >"$LOG"

say() { echo "[$(date '+%F %T')] $*"; }
set_flag() { sed -i '' -E "s/^  context_compression: (true|false)$/  context_compression: $1/" "$CFG"; grep -q "^  context_compression: $1$" "$CFG"; }
finish() { set_flag true; say "$*  (context_compression set back to true)"; }

for item in "$@"; do
  setting=${item%%:*}; rep=${item##*:}
  case $setting in
    base) flag=false; src="" ;;
    imp1) flag=true; src="" ;;
    m2imp1) flag=true; src="$ROOT/spec-copies/5.3" ;;
    *) say "unknown setting $setting"; exit 1 ;;
  esac
  if awk -F'\t' -v s="$setting" -v r="$rep" '$1==s && $2==r && $7!~/retry/ {f=1} END {exit !f}' "$LOG"; then
    say "$setting repeat $rep already done, skipping"; continue
  fi
  if [ -f "$ROOT/m3-runs.stop" ]; then rm -f "$ROOT/m3-runs.stop"; finish "STOPPED on request before $setting r$rep"; exit 0; fi
  set_flag "$flag" || { finish "STOP: could not set context_compression=$flag"; exit 1; }
  shasum -a 256 -c --quiet spec-copies/m3/FROZEN.sha256 || { finish "STOP: frozen agent code changed"; exit 1; }
  if [ -n "$src" ]; then rsync -a --delete --exclude=.gitkeep "$src/" "$SPEC/"
  else find "$SPEC" -mindepth 1 ! -name .gitkeep -exec rm -rf {} +; fi
  mkdir -p "spec-copies/m3/$setting"
  rsync -a --delete "$SPEC/" "spec-copies/m3/$setting/spec/"
  cp "$CFG" "spec-copies/m3/$setting/agent-config.yaml"
  for attempt in 1 2; do
    before=$(ls "$JOBS" 2>/dev/null | sort)
    started=$(date '+%F %T')
    say "starting $setting repeat $rep (context_compression=$flag, attempt $attempt)"
    (cd tasks/slack-clone-course/student-files && ./run_student_openai.sh 3) >"$ROOT/m3-runs.current.log" 2>&1
    finished=$(date '+%F %T')
    job=$(comm -13 <(echo "$before") <(ls "$JOBS" 2>/dev/null | sort) | tail -n 1)
    cost=$(python3 -c 'import json,sys; print("%.4f" % (json.load(open(sys.argv[1])).get("stats", {}).get("cost_usd") or 0))' \
           "$JOBS/$job/result.json" 2>/dev/null || echo 0)
    note=""
    [ -z "$job" ] && { note="no job folder"; cost=0; }
    if python3 -c "import sys; sys.exit(0 if float('$cost') < $CHEAP else 1)"; then
      note="${note:+$note; }quit early"; [ "$attempt" = 1 ] && note="$note; retry"
    fi
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$setting" "$rep" "${job:--}" "$cost" "$started" "$finished" "$note" >>"$LOG"
    say "$setting repeat $rep: job ${job:--}, cost \$$cost${note:+ ($note)}"
    case "$note" in *"quit early"*) [ "$attempt" = 2 ] && { finish "STOP: quit early twice (credits? see m3-runs.current.log)"; exit 1; } ;; *) break ;; esac
  done
done
finish "ALL DONE. Total cost: \$$(awk -F'\t' 'NR>1 {s+=$4} END {printf "%.2f", s}' "$LOG")"
