"""Measure saved course runs without model calls. Action ordinals count issued shell actions from one.

Confirmed live-check turns are a conservative lower bound: both an executable test/client and a
recognizable response must be present. Unconfirmed candidates require transcript review. Automatic
coach reviews are separate from model-issued actions. No raw prompts, commands or tokens are exported.
"""
import argparse
import json
import re
import shlex
from collections import Counter
from datetime import datetime
from pathlib import Path

TOOLS = {"contract_map.py": "map", "coach_probe.py": "coach", "coach_contracts.py": "detail"}
LABEL = {"coach": "coach-probe", "detail": "contract-detail"}
COMMANDS = {"curl", "wget", "websocat", "wscat", "nc", "pytest", "playwright"}
HERE = re.compile(r"<<(-?)\s*['\"]?([A-Za-z_]\w*)['\"]?")
PY = re.compile(r"(?:python(?:[23](?:\.\d+)?)?|pypy3?)$")
REQUEST = re.compile(r"(?:requests|httpx|session|urllib\.request|aiohttp|socket|websockets)\s*\.\s*(?:get|post|put|patch|delete|request|urlopen|connect|create_connection)\s*\(|\bpage\.(?:goto|click|get_by_test_id)\(")
SERVER_OUTPUT = re.compile(r'(?im)^\s*HTTP/\d|["\'](?:node_id|channel_id|message_id|workspace_id|workspaces|channels|messages|token|next_cursor|replies|event_id|reactions|display_name)["\']\s*:|curl:\s*\(\d+\)|ConnectionRefusedError|\bECONNREFUSED\b|^:\S+ (?:001|PING|PONG) |^PONG |<html\b|<!doctype html|^\s*RESULT:\s*\d+ passed,\s*\d+ failed|\b\d+ (?:passed|failed) in [\d.]+s')
MAP_RESULT = re.compile(r'(?m)^\[contract-map\] Source evidence|^(?:Auth|Health|Initial UI hooks|Data-dependent UI hooks):\s*\d+/\d+ seen|^\s*Probable, verify live:')
SKIP_RESULT = re.compile(r"(?i)command not found|syntax error near unexpected|can't open file .*\[Errno 2\]|No module named pytest")
SUBMIT = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"


def commands(command):
    """Extract commands without scanning bodies written to files or quoted examples."""
    chunks, inline_live, pending = [], False, []
    for line in command.replace("\\\n", " ").splitlines():
        if pending:
            delim, tabs, interpreted = pending[0]
            if (line.lstrip("\t") if tabs else line) == delim:
                pending.pop(0)
            elif interpreted and REQUEST.search(line):
                inline_live = True
            continue
        for match in HERE.finditer(line):
            prefix = line[:match.start()].strip()
            interpreted = bool(re.search(r"(?:^|[;&|]\s*)(?:\S*/)?python[\d.]*\s*(?:-\s*)?$", prefix))
            pending.append((match[2], bool(match[1]), interpreted))
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars="|;&()")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            continue
        words = []
        for token in tokens + [";"]:
            if not re.fullmatch(r"[|;&()]+", token):
                words.append(token)
                continue
            while words and (words[0] in {"if","then","do","else","!","env","time","command","{"} or re.match(r"^\w+=", words[0])):
                words.pop(0)
            if words and words[0]=="timeout" and len(words)>2:
                words=words[2:]
            if words:
                chunks.append(words)
            words=[]
    return chunks, inline_live


def inspect_command(command):
    found, client, bare = set(), False, False
    parts, inline = commands(command)
    for words in parts:
        executable = Path(words[0]).name
        script = executable
        if PY.fullmatch(executable) or executable in {"bash", "sh"}:
            args = words[1:]
            if "-c" in args:
                i=args.index("-c")
                if i+1 < len(args):
                    if PY.fullmatch(executable):
                        client |= bool(REQUEST.search(args[i+1]))
                    else:
                        nested, live, _ = inspect_command(args[i+1])
                        found.update(nested)
                        client |= live
                continue
            args=[x for x in args if not x.startswith("-")]
            if args:
                script=Path(args[0]).name
        if "--help" in words or "-h" in words and script in TOOLS:
            continue
        if script in TOOLS:
            found.add(TOOLS[script])
        is_check = (script=="step.sh" and not any(x in words for x in ["--status","--skip"])) or bool(re.fullmatch(r"(?:test|check|probe|verify|smoke)[\w.-]*\.(?:py|sh|js)",script))
        if executable in COMMANDS or is_check or script == "pytest" or script in {"coach_probe.py","coach_contracts.py"}:
            client=True
            bare |= len(parts)==1 and executable in {"curl","wget","websocat","wscat","nc"} and any(re.search(r'127\.0\.0\.1|localhost', arg) for arg in words[1:])
    return found, client or inline, bare


def read(path):
    return json.loads(path.read_text())


def matched_score(text, label):
    values = re.findall(r"(?m)^\[" + re.escape(label) + r"\] (\d+/\d+)\s*$", text)
    return values[-1] if values else None


def measure(job):
    job = Path(job)
    tracefile, = job.glob("*/agent/mini-swe-agent.trajectory.json")
    trace=read(tracefile); trial=read(tracefile.parent.parent/"result.json")
    info=trace["info"]; stats=info["model_stats"]; recorded=trial.get("agent_result") or {}; msgs=trace["messages"]
    out={"job":job.name,"trial":tracefile.parent.parent.name,"exit":info.get("exit_status"),"calls":stats["api_calls"],
         "cost_usd":stats["instance_cost"],"issues":[],"tools":{k:[] for k in TOOLS.values()},
         "coach":{"phase":[],"reserve":[],"review":[],"blocked":[],"release":[]},
         "live_check_turns":[],"candidate_turns":[],"last_failures":{},"submit_actions":[]}
    usage=Counter(); costs=[]; n=0; call_rows=0; usage_rows=0; prompts=[]; pending=None; latest_evidence=None
    for ix,msg in enumerate(msgs):
        role=msg.get("role"); extra=msg.get("extra") or {}; content=msg.get("content","")
        if role=="assistant":
            pending=None; call_rows+=1
            u=(extra.get("response") or {}).get("usage") or {}
            if "prompt_tokens" in u and "completion_tokens" in u:
                usage_rows+=1
                usage["input_tokens"]+=u["prompt_tokens"];usage["output_tokens"]+=u["completion_tokens"]
                usage["cached_input_tokens"]+=(u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
                prompts.append(u["prompt_tokens"])
            if "cost" in extra:costs.append(extra["cost"])
            for item in extra.get("actions") or []:
                n+=1; command=item.get("command",""); kinds,live,bare=inspect_command(command)
                pending=(n,ix,kinds,live,bare)
                if any(Path(w[0]).name in {"echo","printf"} and SUBMIT in w[1:] for w in commands(command)[0]):
                    out["submit_actions"].append(n)
            continue
        if role!="user":continue
        if extra.get("budget_coach_phase"):
            out["coach"]["phase"].append({"phase":extra["budget_coach_phase"],"after_action":n,"message_index":ix})
        if extra.get("budget_coach_reserve"):
            out["coach"]["reserve"].append(n)
        if extra.get("budget_coach_blocked_check_read"):
            out["coach"]["blocked"].append(n);pending=None
        if extra.get("budget_coach_review"):
            rr={"action":n,"message_index":ix,"number":extra["budget_coach_review"],
                "core":matched_score(content,"coach-probe"),"detail":matched_score(content,"contract-detail"),
                "core_failures":extra.get("probe_findings",[]),"detail_failures":extra.get("detail_findings",[]),
                "released":bool(extra.get("release_submission"))}
            final_findings = extra.get("review_findings",rr["core_failures"]+rr["detail_failures"])
            rr["unresolved"]=list(final_findings)
            out["coach"]["review"].append(rr)
            latest_evidence=(n,"automatic review",bool(final_findings));pending=None
        if extra.get("budget_coach_release"):
            out["coach"]["release"].append({"action":n,"prior_findings":extra.get("probe_findings",[])})
        if pending is None or "raw_output" not in extra:continue
        num,cmd_ix,kinds,live,bare=pending;pending=None
        raw=extra.get("raw_output") or "";rc=extra.get("returncode"); executed=False
        visible=content if isinstance(content,str) else ""
        for kind in sorted(kinds):
            if kind=="map": confirmed=bool(MAP_RESULT.search(raw)); score=None
            else:
                score=matched_score(raw,LABEL[kind])
                confirmed=bool(score or re.search(r"(?m)^\["+LABEL[kind]+r"\] (PASS|FAIL) \w+:",raw))
            out["tools"][kind].append({"action":num,"message_index":cmd_ix,"observation_index":ix,
                "confirmed_output":confirmed,"returncode":rc,"score":score})
            if confirmed and kind!="map":
                executed=True
                if score:
                    passed,total=map(int,score.split("/"));latest_evidence=(num,kind,passed<total)
                for verdict,area in re.findall(r"(?m)^\["+LABEL[kind]+r"\] (PASS|FAIL) (\w+):",visible):
                    key=kind+"/"+area
                    if verdict=="PASS":out["last_failures"].pop(key,None)
                    else:out["last_failures"][key]=num
        # Application client/test output corroborates execution; ambiguous compound turns stay candidates.
        if live and (executed or SERVER_OUTPUT.search(raw) or (bare and rc is not None and rc not in (2,126,127) and not SKIP_RESULT.search(raw))):
            out["live_check_turns"].append(num)
        elif live:out["candidate_turns"].append(num)
        result=re.findall(r"(?m)^RESULT:\s*(\d+) passed,\s*(\d+) failed",visible)
        if result and live:
            latest_evidence=(num,"step check",any(int(f)>0 for _,f in result))
    out["memory_note_lines"]=sum(len(re.findall(r"(?m)^\s*(?:[-*]\s*)?MEMORY:\s*\S+",m.get("content") or "")) for m in msgs if m.get("role")=="assistant" and isinstance(m.get("content"),str))
    execution=trial.get("agent_execution") or {}
    started,ended=execution.get("started_at"),execution.get("finished_at")
    out["agent_seconds"]=(datetime.fromisoformat(ended.replace("Z","+00:00"))-datetime.fromisoformat(started.replace("Z","+00:00"))).total_seconds() if started and ended else None
    out["actions"]=n;out["recorded_responses"]=call_rows;out["usage_records"]=usage_rows
    out.update({key:usage[key] for key in ("input_tokens","output_tokens","cached_input_tokens")})
    out["mean_input_tokens_per_recorded_request"]=sum(prompts)/len(prompts) if prompts else None
    out["max_input_tokens"]=max(prompts,default=None)
    out["cache_hit_fraction"]=usage["cached_input_tokens"]/usage["input_tokens"] if usage["input_tokens"] else None
    if call_rows!=out["calls"] or usage_rows!=out["calls"]:out["issues"].append("Some model calls lack a saved assistant response or usage. Token aggregates describe observed usage records.")
    if len(costs)!=out["calls"] or abs(sum(costs)-out["cost_usd"])>0.002:out["issues"].append("Per-response costs do not fully reconcile to the harness total.")
    for key,other in (("cost_usd","cost_usd"),("input_tokens","n_input_tokens"),("output_tokens","n_output_tokens"),("cached_input_tokens","n_cache_tokens")):
        if recorded.get(other) is not None and abs(recorded[other]-out[key])>(0.002 if key=="cost_usd" else 0):
            out["issues"].append(f"Harbor {other} differs from trajectory {key}.")
    ctx=info.get("context_stats") or {};out["compression_enabled"]=bool(ctx.get("enabled"))
    cf=tracefile.parent/"context_log.jsonl"
    logs=[json.loads(l) for l in cf.read_text().splitlines() if l.strip()] if cf.is_file() else []
    full=sum(x["full_chars"] for x in logs); sent=sum(x["sent_chars"] for x in logs)
    out.update(context_log_rows=len(logs),full_history_chars=full,model_view_chars=sent,
               context_removed_pct=100*(1-sent/full) if full else None,compactions=ctx.get("n_compactions",0),
               compacted_call_numbers=[x["n_calls"] for x in logs if x.get("compacted")])
    if ctx.get("enabled") and (len(logs)!=out["calls"] or len(out["compacted_call_numbers"])!=out["compactions"]):
        out["issues"].append("Compression log coverage differs from the recorded calls/compactions.")
    status="did not submit" if out["exit"]!="Submitted" else "needs manual review"
    if out["exit"]=="Submitted" and latest_evidence and out["submit_actions"] and latest_evidence[0]>=out["submit_actions"][-1]-1:
        status=("assessed failures visible at submission" if latest_evidence[2] else "last assessed sample passed")
    out["submission"]={"status":status,"last_assessed":latest_evidence,
        "scope":"Only observed sampled evidence. Earlier potentially unresolved failures require transcript review."}
    return out


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs",type=Path,nargs="+")
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    payload=json.dumps([measure(p) for p in args.jobs],indent=2,allow_nan=False)+"\n"
    if args.output:args.output.write_text(payload)
    else:print(payload,end="")
