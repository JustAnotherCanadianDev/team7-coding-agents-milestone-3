"""Deterministic context compression and selective memory for long-horizon runs.

The agent keeps its full transcript in ``self.messages``; this module only builds the (smaller)
list that is sent to the model. Compression happens in discrete *compaction events*: between
two events the view is append-only, so the provider's prompt-prefix cache keeps working.

View layout after a compaction:
    [system, instance, <ancient-steps summary>, <pinned ancient turns>, <compressed old turns>,
     <memory block>, <recent turns verbatim ...>]
"""

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")
COMMAND_BLOCK = re.compile(r"```mswea_bash_command\s*\n(.*?)```", re.DOTALL)
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n(.*?)\n\2(?=\s|$)", re.DOTALL)
IMPORTANT_LINE = re.compile(
    r"error|exception|traceback|fail|passed|pass\b|ok\b|assert|warning|denied|refused|not found|"
    r"cannot|unable|exit code|status[ =:]+\d|HTTP/\S+ \d{3}|\b[45]\d\d\b|summary|total|✓|✗|❌|✅",
    re.IGNORECASE,
)
ERROR_LINE = re.compile(
    r"\b(?:\w+Error|\w+Exception|Traceback|FAIL(?:ED)?|failed|AssertionError|SyntaxError|"
    r"not found|refused|cannot|undefined)\b",
    re.IGNORECASE,
)
SUMMARY_LINE = re.compile(r"\d+\s+(?:passed|failed|PASS|FAIL)|(?:PASS|FAIL)(?:ED)?\s*[:=]?\s*\d+|\b\d+/\d+\b", re.I)
CHECK_CMD = re.compile(
    r"pytest|npm\s+(?:run\s+)?test|node\s+--test|jest|vitest|go\s+test|step\.sh(?!\s+--skip)|check_\w+\.sh|"
    r"regression\.sh|coach_probe\.py|coach_contracts\.py|run_tests|unittest|\bcurl\b",
)
READ_SEGMENT = re.compile(
    r"^\s*(?:cat|nl(?:\s+-ba)?|head|tail|sed\s+-n|less|grep|rg|ls|wc|find|printf|echo|file|stat)\b"
)
READ_PATHS = re.compile(r"(?:^|&&|;|\|\||\bthen|\bdo|\n)\s*(?:cat|nl(?:\s+-\w+)*|head|tail|sed\s+-n\s+'[^']*')((?:\s+-\S+)*)((?:\s+[^\s|;&<>()]+)+)")
WRITE_PATHS = re.compile(
    r"(?:>>?|\btee(?:\s+-a)?)\s*['\"]?(/?[\w./-]+\.\w+)|sed\s+-i\S*\s+(?:'[^']*'|\"[^\"]*\")\s+([\w./-]+)|"
    r"open\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"][wa]|(?:Path\(\s*['\"]([^'\"]+)['\"]\s*\)\.write_text)"
)
NOISE_PATH = re.compile(r"__pycache__|\.pyc$|\.db(?:-journal|-wal|-shm)?$|\.sqlite3?$|\.log$|node_modules|/\.git/|\.pid$")
MEMORY_NOTE = re.compile(r"^\s*(?:[-*]\s*)?MEMORY:\s*(.+)$", re.MULTILINE)


@dataclass
class Turn:
    step: int  # 1-based count of assistant messages; 0 for a leading orphan
    start: int  # index into messages
    end: int  # exclusive
    assistant: dict | None
    observations: list[dict]

    @property
    def command(self) -> str:
        if not self.assistant:
            return ""
        actions = self.assistant.get("extra", {}).get("actions") or []
        if actions:
            return actions[0].get("command", "")
        m = COMMAND_BLOCK.search(_text(self.assistant))
        return m.group(1).strip() if m else ""

    @property
    def obs(self) -> dict | None:
        return next((o for o in self.observations if "raw_output" in o.get("extra", {})), None)

    @property
    def raw_output(self) -> str:
        return self.obs["extra"].get("raw_output", "") if self.obs else ""

    @property
    def visible_output(self) -> str:
        """Compression must not reintroduce output hidden by the course observation template."""
        rendered = _text(self.obs) if self.obs else ""
        if "<elided_chars>" in rendered and "<output_tail>" in rendered:
            return rendered
        return self.raw_output

    @property
    def returncode(self):
        return self.obs["extra"].get("returncode") if self.obs else None

    @property
    def is_format_error(self) -> bool:
        return any(o.get("extra", {}).get("interrupt_type") == "FormatError" for o in self.observations)


@dataclass
class ContextManager:
    keep_recent_turns: int = 10
    mid_turns: int = 25
    compact_threshold_tokens: int = 30000
    min_turns_between_compactions: int = 10
    max_output_chars: int = 1500
    watch_dir: str = "/app"
    frozen: list[dict] = field(default_factory=list)
    boundary: int = 2
    n_compactions: int = 0
    last_rule_chars: dict = field(default_factory=dict)
    tokens_saved_est: int = 0
    last_view_chars: int = 0

    # ------------------------------------------------------------------ view
    def build_view(self, messages: list[dict]) -> tuple[list[dict], bool]:
        """Return (view, compacted_now)."""
        compacted = False
        if self.should_compact(messages):
            self.compact(messages)
            compacted = True
        view = messages[:2] + self.frozen + [_strip(m) for m in messages[self.boundary :]]
        self.last_view_chars = _chars(view)
        self.tokens_saved_est += max(0, _chars(messages) - self.last_view_chars) // 4
        return view, compacted

    def should_compact(self, messages: list[dict]) -> bool:
        turns_since = sum(1 for m in messages[self.boundary :] if m.get("role") == "assistant")
        if turns_since < self.keep_recent_turns + self.min_turns_between_compactions:
            return False
        tokens = _last_prompt_tokens(messages) or (self.last_view_chars + _chars(messages[-2:])) // 4
        return tokens > self.compact_threshold_tokens

    def compact(self, messages: list[dict]) -> None:
        turns = split_turns(messages)
        if len(turns) <= self.keep_recent_turns:
            return
        cut = len(turns) - self.keep_recent_turns
        old, recent = turns[:cut], turns[cut:]
        self.boundary = recent[0].start
        self.frozen, self.last_rule_chars = self.compress_turns(old, turns)
        self.frozen.append({"role": "user", "content": render_memory(turns, self, len(old))})
        self.n_compactions += 1

    # ---------------------------------------------------------- compression
    def compress_turns(self, old: list["Turn"], all_turns: list["Turn"]) -> tuple[list[dict], dict]:
        rules: Counter = Counter()
        modified = modification_steps(all_turns, self.watch_dir)
        pinned = pinned_steps(all_turns)
        later_dup = duplicate_targets(old)
        n_ancient = max(0, len(old) - self.mid_turns)
        ancient_lines, out_ancient, out_mid = [], [], []
        for i, t in enumerate(old):
            before = _chars(_strip(m) for m in messages_of(t))
            if t.is_format_error and not t.assistant:
                rules["format_error_drop"] += before
                continue
            if i < n_ancient and pinned.get(t.step) not in ("check", "spec_readme"):
                ancient_lines.append(one_line(t))
                rules["ancient_summary"] += before
                continue
            msgs = self.compress_turn(t, modified, pinned, later_dup, rules)
            rules["saved_total"] += max(0, before - _chars(msgs))
            (out_ancient if i < n_ancient else out_mid).extend(msgs)
        out = []
        if ancient_lines:
            out.append(
                {
                    "role": "user",
                    "content": "<context_summary>\nEarlier steps, one line each (outputs dropped to save context; "
                    "re-run a command if you need its output again):\n" + "\n".join(ancient_lines) + "\n</context_summary>",
                }
            )
            rules["saved_total"] += max(0, rules["ancient_summary"] - _chars(out))
        return out + out_ancient + out_mid, dict(rules)

    def compress_turn(self, t: Turn, modified: dict, pinned: set, later_dup: dict, rules: Counter) -> list[dict]:
        out = []
        if t.assistant:
            out.append({"role": "assistant", "content": compress_assistant(_text(t.assistant), t.step)})
            rules["assistant_elision"] += max(0, len(_text(t.assistant)) - len(out[-1]["content"]))
        for o in t.observations:
            if o is not t.obs:
                out.append({"role": o.get("role", "user"), "content": _text(o)})
                continue
            body, rule = self.compress_observation(t, modified, pinned, later_dup)
            rules[rule] += max(0, len(_text(o)) - len(body))
            out.append({"role": o.get("role", "user"), "content": body})
        return out

    def compress_observation(self, t: Turn, modified: dict, pinned: set, later_dup: dict) -> tuple[str, str]:
        head = f"[step {t.step}] <returncode>{t.returncode}</returncode>\n"
        if pinned.get(t.step, "").startswith("spec"):
            return _text(t.obs), "pinned"
        if t.step in later_dup:
            return head + f"<output>[same command and output as step {later_dup[t.step]}, shown later]</output>", "dedup"
        if t.step not in pinned and is_read_only(t.command):
            stale = sorted(
                (p, s) for p in read_paths(t.command, self.watch_dir) for s in modified.get(p, []) if s > t.step
            )
            if stale:
                p, s = stale[0]
                return (
                    head + f"<output>[stale: contents of {p} as of step {t.step} removed — the file was modified at "
                    f"step {s}; re-read it if you need the current version]</output>",
                    "stale_invalidation",
                )
        return head + "<output>\n" + compress_output(t.visible_output, self.max_output_chars) + "\n</output>", "output_compression"


# ---------------------------------------------------------------- helpers
def _text(m: dict) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(p.get("text", "") for p in c if isinstance(p, dict))
    return "" if c is None else str(c)


def _strip(m: dict) -> dict:
    return {k: v for k, v in m.items() if k != "extra"}


def _chars(msgs) -> int:
    return sum(len(_text(m)) for m in msgs)


def _last_prompt_tokens(messages: list[dict]) -> int:
    """prompt_tokens the provider reported for the latest request (0 if unknown)."""
    for m in reversed(messages):
        if m.get("role") == "assistant":
            usage = (m.get("extra", {}).get("response") or {}).get("usage") or {}
            return usage.get("prompt_tokens") or 0
    return 0


def messages_of(t: Turn) -> list[dict]:
    return ([t.assistant] if t.assistant else []) + t.observations


def split_turns(messages: list[dict]) -> list[Turn]:
    turns: list[Turn] = []
    step = 0
    for i in range(2, len(messages)):
        m = messages[i]
        if m.get("role") == "exit":
            break
        if m.get("role") == "assistant":
            step += 1
            turns.append(Turn(step, i, i + 1, m, []))
        elif turns and turns[-1].assistant is not None and not _is_fe(m):
            turns[-1].observations.append(m)
            turns[-1].end = i + 1
        else:
            turns.append(Turn(step, i, i + 1, None, [m]))
    return turns


def _is_fe(m: dict) -> bool:
    return m.get("extra", {}).get("interrupt_type") == "FormatError"


def _norm(path: str, watch_dir: str) -> str:
    path = path.strip("'\"")
    return path if path.startswith("/") else f"{watch_dir.rstrip('/')}/{path.removeprefix('./')}"


def strip_heredocs(cmd: str) -> str:
    return HEREDOC.sub("<<HEREDOC", cmd)


def segments(cmd: str) -> list[str]:
    return [s for s in re.split(r"&&|\|\||;|\||\n", strip_heredocs(cmd)) if s.strip()]


def is_read_only(cmd: str) -> bool:
    return bool(cmd) and "<<" not in cmd and all(READ_SEGMENT.match(s) for s in segments(cmd)) and ">" not in cmd


def read_paths(cmd: str, watch_dir: str) -> set[str]:
    paths = set()
    for _, args in READ_PATHS.findall(cmd):
        for a in args.split():
            if not a.startswith("-") and not re.fullmatch(r"\d+(,\d+)?p?", a):
                paths.add(_norm(a, watch_dir))
    return paths


SCRIPT_WRITE = re.compile(r"\.write\(|write_text\(|sed\s+-i|\bmv\b|\bcp\b|>\s*\S")
PATH_LITERAL = re.compile(r"['\"](/(?:app|tmp)/[\w./-]+\.\w+)['\"]")


def write_paths(cmd: str, watch_dir: str) -> set[str]:
    """Regex fallback for files a command writes (the per-step probe is the ground truth)."""
    paths = {p for p in PATH_LITERAL.findall(cmd) if not NOISE_PATH.search(p)} if SCRIPT_WRITE.search(cmd) else set()
    for groups in WRITE_PATHS.findall(strip_heredocs(cmd)):
        for g in groups:
            if g and not g.startswith("/dev/") and not NOISE_PATH.search(g):
                paths.add(_norm(g, watch_dir))
    return paths


def modification_steps(turns: list[Turn], watch_dir: str) -> dict[str, list[int]]:
    """path -> steps at which it was modified (probe ground truth + regex fallback)."""
    mods: dict[str, list[int]] = {}
    for t in turns:
        changed = set((t.obs or {}).get("extra", {}).get("changed_files") or []) | write_paths(t.command, watch_dir)
        for p in changed:
            mods.setdefault(p, []).append(t.step)
    return mods


def check_signature(cmd: str) -> str:
    return re.sub(r"\s+", " ", cmd.strip())[:200]


def check_key(cmd: str) -> str:
    """The check invocation inside a command (e.g. `bash /spec/step.sh 23` at the end of an edit script)."""
    found = [seg for seg in segments(cmd) if CHECK_CMD.search(seg)]
    return re.sub(r"\s+", " ", found[-1].strip())[:120] if found else ""


def is_spec_read(cmd: str) -> bool:
    return "<<" not in cmd and "step.sh" not in cmd and any(p.startswith("/spec/") for p in read_paths(cmd, "/"))


def pinned_steps(turns: list[Turn]) -> dict[int, str]:
    """step -> reason. /spec reads are kept verbatim (README.md forever, other spec files until they age into the
    one-line summary); the latest run of each check command is never summarized away."""
    pinned: dict[int, str] = {}
    latest_check: dict[str, int] = {}
    for t in turns:
        if not t.assistant:
            continue
        cmd = t.command
        if is_spec_read(cmd):
            pinned[t.step] = "spec_readme" if "/spec/README.md" in cmd else "spec"
        elif check_key(cmd):
            latest_check[check_key(cmd)] = t.step
    for step in latest_check.values():
        pinned.setdefault(step, "check")
    return pinned


def duplicate_targets(turns: list[Turn]) -> dict[int, int]:
    """step -> later step with identical command and output."""
    last: dict[str, int] = {}
    dup: dict[int, int] = {}
    for t in reversed(turns):
        if not t.assistant or t.obs is None:
            continue
        key = hashlib.sha1(f"{check_signature(t.command)}\0{t.raw_output}".encode()).hexdigest()
        if key in last:
            dup[t.step] = last[key]
        else:
            last[key] = t.step
    return dup


def compress_output(text: str, max_chars: int = 1500, head: int = 15, tail: int = 20, ctx: int = 2) -> str:
    lines = _collapse_repeats(ANSI.sub("", text).splitlines())
    joined = "\n".join(lines)
    if len(joined) <= max_chars:
        return joined
    keep = set(range(min(head, len(lines)))) | set(range(max(0, len(lines) - tail), len(lines)))
    important = [i for i, line in enumerate(lines) if IMPORTANT_LINE.search(line)][:60]
    for i in important:
        keep |= set(range(max(0, i - ctx), min(len(lines), i + ctx + 1)))
    out, prev = [], -1
    for i in sorted(keep):
        if i > prev + 1:
            out.append(f"... [{i - prev - 1} lines omitted] ...")
        out.append(lines[i][:400])
        prev = i
    if prev < len(lines) - 1:
        out.append(f"... [{len(lines) - 1 - prev} lines omitted] ...")
    return "\n".join(out)


def _collapse_repeats(lines: list[str]) -> list[str]:
    out: list[str] = []
    n = 0
    for line in lines + [None]:  # type: ignore[list-item]
        if out and line == out[-1]:
            n += 1
            continue
        if n:
            out[-1] = f"{out[-1]}  (×{n + 1})"
        n = 0
        if line is not None:
            out.append(line)
    return out


def elide_heredocs(cmd: str, max_lines: int = 30) -> str:
    def repl(m: re.Match) -> str:
        body = m.group(4).splitlines()
        if len(body) <= max_lines:
            return m.group(0)
        q, tag, rest = m.group(1), m.group(2), m.group(3)
        kept = "\n".join(body[:3])
        return f"<<{q}{tag}{q}{rest}\n{kept}\n# ... [{len(body) - 3} more lines elided from context; the result is on disk] ...\n{tag}"

    return HEREDOC.sub(repl, cmd)


def compress_assistant(content: str, step: int, thought_chars: int = 400, cmd_chars: int = 2500) -> str:
    m = COMMAND_BLOCK.search(content)
    thought = (content[: m.start()] if m else content).strip()
    notes = MEMORY_NOTE.findall(thought)
    if len(thought) > thought_chars:
        thought = thought[:thought_chars].rstrip() + " …"
        thought += "".join(f"\nMEMORY: {n}" for n in notes if f"MEMORY: {n}" not in thought)
    if not m:
        return f"[step {step}] {thought}"
    cmd = elide_heredocs(m.group(1).rstrip("\n"))
    if len(cmd) > cmd_chars:
        cmd = cmd[:cmd_chars] + f"\n# ... [{len(cmd) - cmd_chars} chars elided] ..."
    return f"[step {step}] {thought}\n\n```mswea_bash_command\n{cmd}\n```"


NO_FAILURES = re.compile(r"\b0\s+(?:failed|failures|errors?)\b|\bfailed\s*[:=]\s*0\b", re.I)
FAILING = re.compile(r"\b[1-9]\d*\s+(?:failed|failures|errors?)\b|^\s*FAIL\b|Traceback|\w+Error\b", re.I | re.M)


def first_error(text: str) -> str:
    for line in ANSI.sub("", text).splitlines():
        if ERROR_LINE.search(line) and not NO_FAILURES.search(line):
            return line.strip()[:200]
    return ""


def is_failing(t: Turn) -> bool:
    return t.returncode not in (0, None) or bool(FAILING.search(ANSI.sub("", t.visible_output)))


def one_line(t: Turn) -> str:
    if not t.assistant:
        if t.is_format_error:
            return f"step {t.step}: (format error, dropped)"
        return f"step {t.step}: earlier user or agent notice"
    cmd = re.sub(r"\s+", " ", HEREDOC.sub("<<heredoc", t.command))[:150]
    lines = [ln for ln in ANSI.sub("", t.visible_output).splitlines() if ln.strip()]
    detail = first_error(t.visible_output) or (lines[-1].strip()[:120] if lines else "")
    return f"step {t.step}: $ {cmd} → rc={t.returncode}" + (f" | {detail}" if detail else "")


def check_summary(output: str) -> str:
    lines = [ln.strip() for ln in ANSI.sub("", output).splitlines() if SUMMARY_LINE.search(ln)]
    return lines[-1][:200] if lines else ""


def render_memory(turns: list[Turn], cm: ContextManager, n_old: int) -> str:
    mods = modification_steps(turns, cm.watch_dir)
    files = sorted(
        ((p, s) for p, s in mods.items() if not NOISE_PATH.search(p)), key=lambda kv: kv[1][-1], reverse=True
    )[:40]
    checks: dict[str, Turn] = {}
    for t in turns:
        key = check_key(t.command) if t.assistant else ""
        if key and "curl" not in key:
            checks[key] = t
    unresolved = []
    for sig, t in checks.items():
        err = first_error(t.visible_output)
        if is_failing(t):
            unresolved.append(f"- step {t.step} `{sig[:100]}` rc={t.returncode}: {err or '(non-zero exit)'}")
    for t in turns[-(cm.keep_recent_turns + 5) :]:
        if t.assistant and t.returncode not in (0, None) and not check_key(t.command) and not is_read_only(t.command):
            unresolved.append(f"- step {t.step} `{check_signature(t.command)[:100]}` rc={t.returncode}: {first_error(t.visible_output)}")
    notes: list[str] = []
    for t in turns:
        if t.assistant:
            for n in MEMORY_NOTE.findall(_text(t.assistant)):
                if n.strip() not in notes:
                    notes.append(n.strip())
    out = ["<memory>", f"Context was compacted (compaction #{cm.n_compactions + 1}): steps 1–{turns[n_old - 1].step} are "
           "summarized or compressed above; the last steps are shown verbatim below. This block is rebuilt automatically."]
    out.append("\n## Files modified (path: steps)")
    out += [f"- {p}: {', '.join(map(str, s[-5:]))}" + (f" (+{len(s) - 5} earlier)" if len(s) > 5 else "") for p, s in files] or ["- (none detected)"]
    out.append("\n## Latest result of each check/test command")
    out += [f"- step {t.step} `{sig[:120]}` rc={t.returncode}: {check_summary(t.visible_output) or first_error(t.visible_output) or 'no summary line'}"
            for sig, t in checks.items()][-15:] or ["- (none run yet)"]
    out.append("\n## Unresolved errors (latest output still failing)")
    out += unresolved[-12:] or ["- (none)"]
    out.append("\n## Your MEMORY: notes (most recent last)")
    out += [f"- {n[:300]}" for n in notes[-40:]] or ["- (none yet — add `MEMORY: ...` lines to your THOUGHT to record decisions and TODOs)"]
    # Coach observations have their own metadata and never masquerade as shell stdout.
    # Keep their latest decisions even after the associated turns age into the one-line region.
    coach = {}
    for turn in turns:
        for observation in turn.observations:
            event = observation.get("extra", {})
            if phase := event.get("budget_coach_phase"):
                coach["phase"] = f"Phase {phase} after step {turn.step}."
            if event.get("budget_coach_reserve"):
                coach["reserve"] = f"Budget reserve reminder issued after step {turn.step}."
            if event.get("budget_coach_blocked_check_read"):
                coach["guard"] = f"At step {turn.step} checker source inspection was blocked. Run the checks and use their output."
            if event.get("budget_coach_review"):
                findings = ", ".join(event.get("review_findings", event.get("probe_findings", []))) or "all sampled journeys passed"
                decision = "released" if event.get("release_submission") else "deferred"
                coach["review"] = f"Latest automatic review at step {turn.step} was {decision}. Recorded outcome: {findings}."
    if coach:
        out.append("\n## Latest budget coach state")
        out.extend(f"- {line}" for line in coach.values())
    out.append("</memory>")
    return "\n".join(out)
