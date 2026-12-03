"""Optional in-run evidence for a course agent. Enable with /spec/budget-coach.enabled."""
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from posixpath import normpath
import re
import shlex
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from minisweagent.agents.default import DefaultAgent

PROBE_COMMAND = "/opt/test-venv/bin/python /spec/coach_probe.py"
DETAIL_COMMAND = "/opt/test-venv/bin/python /spec/coach_contracts.py"
DETAIL_AREAS = ("membership", "paging", "pins", "archive", "replay")
COURSE_SECONDS = 3000  # Harbor's external deadline when the agent has no shorter limit.
AREAS = ("boot", "redis", "identity", "channels", "messages", "roles", "files", "events", "irc", "browser")
PHASES = (
    (0.00, "boot", "Read /spec/README.md. Start the cluster and exercise a basic cross-node message flow."),
    (0.30, "broaden", "Choose an unverified contract area, extend it, and check actual HTTP responses or browser behavior."),
    (0.60, "integrate", "Keep a WebSocket or IRC subscriber connected while writing from another node. Test the browser too."),
    (0.82, "verify", "Run the live coach probe. Inspect its first failing workflow and recheck after repairing it."),
)


READERS = {"cat", "less", "more", "head", "tail", "sed", "awk", "grep", "egrep", "fgrep", "rg", "nl", "bat", "batcat"}
SEPARATORS = {";", ";;", "|", "|&", "||", "&", "&&", "(", ")"}


def check_source_operand(word: str, cwd: PurePosixPath, broad_search: bool) -> str | None:
    path = PurePosixPath(normpath(cwd / word))
    if not path.is_relative_to("/spec"):
        return None
    protected = ("checks" in path.parts or path.name in {"lib.sh", "regression.sh"}
                 or path.name.endswith(("_core.py", "_core.sh")))
    # A recursive search of these Run 5.3 directories also searches their checks.
    if broad_search and (path == PurePosixPath("/spec") or
                         (len(path.parts) == 3 and path.name in {"roles", "channels", "features", "cluster", "irc-ui"}) or
                         (Path(path) / "checks").is_dir()):
        protected = True
    return str(path) if protected else None


def reader_target(words: list[str], cwd: PurePosixPath, reads_stdin: bool) -> str | None:
    reader = PurePosixPath(words[0]).name
    if reader not in READERS or "--files" in words:
        return None
    search = reader in {"rg", "grep", "egrep", "fgrep"}
    recursive = reader == "rg" or (search and any(
        w in {"--recursive", "--dereference-recursive"} or re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", w)
        for w in words[1:]
    ))
    args, includes = [], []
    needs_pattern = search or reader in {"sed", "awk"}
    opts = iter(words[1:])
    for w in opts:
        if w == "<":
            reads_stdin = True
            value = next(opts, "")
            if value:
                args.append(value)
        elif w in {"<<", "<<<"}:
            reads_stdin = True
            next(opts, None)
        elif w == "-":
            reads_stdin = True
        elif w in {">", ">>", ">&"}:
            next(opts, None)
        elif w == "--":
            continue
        elif w in {"-e", "--regexp", "--expression", "-f", "--file"}:
            needs_pattern = False
            value = next(opts, "")
            if w in {"-f", "--file"}:
                args.append(value)
        elif w in {"--glob", "--iglob", "-g", "--include", "-t", "--type"} and search:
            value = next(opts, "")
            includes.append("*.md" if w in {"-t", "--type"} and value in {"md", "markdown"} else value)
        elif w.startswith(("--include=", "--glob=", "--iglob=")):
            includes.append(w.split("=", 1)[1])
        elif w in {"-tmd", "--type=md", "-tmarkdown", "--type=markdown"}:
            includes.append("*.md")
        elif w.startswith("-g") and reader == "rg":
            includes.append(w[2:])
        elif w in {"-A", "-B", "-C", "-m", "--max-count", "--context"} or (reader == "awk" and w in {"-F", "-v"}):
            next(opts, None)
        elif w.startswith(("--regexp=", "--expression=", "-e")):
            needs_pattern = False
        elif not w.startswith("-"):
            if needs_pattern:
                needs_pattern = False
            else:
                args.append(w)
    positive = [g for g in includes if not g.startswith("!")]
    markdown_only = bool(positive) and all(g.endswith((".md", ".markdown")) for g in positive)
    for arg in (args or (["."] if recursive and not reads_stdin else [])):
        target = check_source_operand(arg, cwd, recursive and not markdown_only)
        if target:
            return target
    return None


def source_read_target(command: str) -> str | None:
    """Spot explicit shell readers of checker source. Ignore quoted heredoc payloads used to write app files."""
    if "spec" not in command:
        return None
    cwd = PurePosixPath("/app")
    scopes = []
    heredocs = []
    pending = ""
    piped = False
    for line in command.replace("\\\n", "").splitlines():
        if heredocs:
            delimiter, strip_tabs = heredocs[0]
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                heredocs.pop(0)
            continue
        pending += line + "\n"
        lexer = shlex.shlex(pending, posix=True, punctuation_chars="|;&()<>")
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:  # A quoted word may span multiple lines.
            continue
        pending = ""
        for i, t in enumerate(tokens[:-1]):
            if t == "<<":
                delimiter = tokens[i + 1]
                heredocs.append((delimiter.removeprefix("-"), delimiter.startswith("-")))
        words = []
        if not tokens:
            continue
        for t in (tokens if tokens[-1] in {"|", "|&"} else [*tokens, ";"]):
            if t not in SEPARATORS:
                words.append(t)
                continue
            while words and (words[0] in {"if", "then", "else", "do", "!", "command", "env"}
                             or re.match(r"^[a-zA-Z_][a-zA-Z_0-9]*=", words[0])):
                words.pop(0)
            if len(words) >= 2 and words[0] == "cd":
                cwd = PurePosixPath(normpath(cwd / words[-1]))
            if words:
                target = reader_target(words, cwd, piped)
                if target:
                    return target
            if t == "(":
                scopes.append(cwd)
            if t == ")" and scopes:
                cwd = scopes.pop()
            piped = t in {"|", "|&"}
            words = []
    return None


def probe_findings(output: dict, areas: tuple[str, ...] = AREAS, tag: str = "coach-probe") -> tuple[bool, tuple[str, ...]]:
    """Accept success only when all named rows, the summary and the exit status agree."""
    lines = output.get("output", "").strip().splitlines()
    rows = [m.groups() for line in lines if (m := re.match(rf"^\[{re.escape(tag)}\] (PASS|FAIL) ([\w-]+):", line))]
    failures = tuple(area for status, area in rows if status == "FAIL")
    total = f"[{tag}] {len(areas) - len(failures)}/{len(areas)}"
    if (tuple(area for _, area in rows) != areas or lines[-1:] != [total]
            or output.get("exception_info") or output.get("returncode") != int(bool(failures))):
        return False, (f"{tag} did not produce a complete result",)
    return not failures, failures


@dataclass
class BudgetCoach:
    map_available: bool = False
    step_runner: bool = False
    detail_available: bool = False
    reserve_announced: bool = False
    phase: int = -1
    reviews: int = 0
    last_call: int = -1
    last_findings: tuple[str, ...] = ()

    @classmethod
    def from_spec(cls, spec: Path = Path("/spec")) -> "BudgetCoach | None":
        if not (spec / "budget-coach.enabled").is_file():
            return None
        return cls(map_available=(spec / "contract_map.py").is_file(), step_runner=(spec / "step.sh").is_file(),
                   detail_available=(spec / "coach_contracts.py").is_file())

    def guard_check_source(self, agent: "DefaultAgent", message: dict) -> list[dict] | None:
        for action in message.get("extra", {}).get("actions", []):
            target = source_read_target(action.get("command", ""))
            if target:
                return agent.add_messages(agent.model.format_message(
                    role="user", content=(
                        "[budget-coach spec guard] The command would inspect protected check source and was not run. "
                        + ("Read the current step specification, run bash /spec/step.sh and use its results."
                           if self.step_runner else "Run the checks and inspect your own app using their results.")
                    ), extra={"budget_coach_blocked_check_read": True, "check_source_path": target},
                ))
        return None

    def resources(self, agent: "DefaultAgent") -> tuple[int, float]:
        duration = agent.config.wall_time_limit_seconds or COURSE_SECONDS
        elapsed = max(0, int(time.time() - agent._start_time))
        spend = agent.cost / agent.config.cost_limit if agent.config.cost_limit > 0 else 0.0
        return max(0, duration - elapsed), max(elapsed / duration, spend)

    def announce_phase(self, agent: "DefaultAgent") -> None:
        remaining, used = self.resources(agent)
        phase = max(i for i, (threshold, _, _) in enumerate(PHASES) if used >= threshold)
        phase = max(phase, min(agent.n_calls // 12, len(PHASES) - 1))
        if phase > self.phase:
            self.phase = phase
            _, label, advice = PHASES[phase]
            if self.step_runner:
                advice += " Follow the current step in /spec/step.sh. Run the supplied checks without reading their source."
            if label == "broaden" and self.map_available:
                advice += " Run python3 /spec/contract_map.py and verify a relevant gap with a live request."
            if label == "verify":
                advice += f" Use {PROBE_COMMAND}."
            agent.add_messages(agent.model.format_message(
                role="user",
                content=(f"[budget-coach {label}] {agent.n_calls} calls, ${agent.cost:.2f} spent, "
                         f"about {remaining // 60} minutes left. {advice}"),
                extra={"budget_coach_phase": label},
            ))
        limit = agent.config.cost_limit
        if limit > 0 and agent.cost >= 0.70 * limit and not self.reserve_announced:
            self.reserve_announced = True
            advice = ("If a check is stuck, capture the real error and the failing UI or HTTP state "
                      "before another edit. Leave time and funds for verification and submission.")
            if self.step_runner:
                advice += " Use the retry and skip rules in /spec/README.md."
            agent.add_messages(agent.model.format_message(
                role="user", content=f"[budget-coach reserve] About ${max(0, limit - agent.cost):.2f} remains. {advice}",
                extra={"budget_coach_reserve": True},
            ))

    def review(self, agent: "DefaultAgent") -> list[dict] | None:
        """Return a repair observation on deferral, or let the original submission exit."""
        remaining, used = self.resources(agent)
        allowance = sum(1 - used >= threshold for threshold in (0.12, 0.25, 0.45))
        if remaining < 90 or self.reviews >= allowance:
            last = ", ".join(self.last_findings) or "no unresolved check recorded"
            agent.add_messages(agent.model.format_message(
                role="user", content=f"[budget-coach release] Review limit reached. Last result: {last}.",
                extra={"budget_coach_release": True, "probe_findings": list(self.last_findings)},
            ))
            return None

        self.reviews += 1
        output = agent.env.execute({"command": PROBE_COMMAND})
        passed, primary_findings = probe_findings(output)
        findings = primary_findings
        evidence = f"Ran {PROBE_COMMAND}\nReturn code: {output.get('returncode')}\n{output.get('output', '')}\n{output.get('exception_info') or ''}"
        meta = {"probe_command": PROBE_COMMAND, "probe_returncode": output.get("returncode"),
                "probe_findings": list(primary_findings)}
        if passed and self.detail_available:
            detail = agent.env.execute({"command": DETAIL_COMMAND})
            passed, detail_findings = probe_findings(detail, DETAIL_AREAS, "contract-detail")
            findings = detail_findings
            evidence += f"\nRan {DETAIL_COMMAND}\nReturn code: {detail.get('returncode')}\n{detail.get('output', '')}\n{detail.get('exception_info') or ''}"
            meta.update(detail_command=DETAIL_COMMAND, detail_returncode=detail.get("returncode"),
                        detail_findings=list(detail_findings))
        unchanged_retry = agent.n_calls == self.last_call + 1 and findings == self.last_findings
        self.last_call, self.last_findings = agent.n_calls, findings
        release = passed or unchanged_retry or self.reviews >= 3
        if passed:
            decision = "All sampled checks passed. Releasing the requested submission."
        elif release:
            decision = "Releasing the requested submission with unresolved findings: " + ", ".join(findings)
        else:
            decision = ("Submission deferred. Use the observed failures to repair the app, then run the probe again."
                        + (" Preserve the step order in /spec/README.md." if self.step_runner else ""))
        observed = agent.add_messages(agent.model.format_message(
            role="user",
            content=f"[budget-coach review {self.reviews}] {evidence}\n{decision}",
            extra={"budget_coach_review": self.reviews, "release_submission": release,
                   "review_findings": list(findings), **meta},
        ))
        return None if release else observed
