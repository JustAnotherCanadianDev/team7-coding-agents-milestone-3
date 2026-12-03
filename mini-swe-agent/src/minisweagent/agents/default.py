"""Basic agent class. See https://mini-swe-agent.com/latest/advanced/control_flow/ for visual explanation
or https://minimal-agent.com for a tutorial on the basic building principles.
"""

import json
import logging
import time
import traceback
from pathlib import Path

from jinja2 import StrictUndefined, Template
from pydantic import BaseModel

from minisweagent import Environment, Model, __version__
from minisweagent.agents.brian_coach import BudgetCoach
from minisweagent.agents.context_manager import ContextManager
from minisweagent.exceptions import FormatError, InterruptAgentFlow, LimitsExceeded, Submitted, TimeExceeded
from minisweagent.utils.serialize import recursive_merge


class AgentConfig(BaseModel):
    """Check the config files in minisweagent/config for example settings."""

    system_template: str
    """Template for the system message (the first message)."""
    instance_template: str
    """Template for the first user message specifying the task (the second message overall)."""
    step_limit: int = 0
    """Maximum number of steps the agent can take."""
    cost_limit: float = 3.0
    """Stop agent after exceeding (!) this cost."""
    wall_time_limit_seconds: int = 0
    """Stop agent after this many seconds of wall-clock time. 0 means no limit."""
    max_consecutive_format_errors: int = 25
    """Exit after this many format errors in a row (0 = no limit). Set high (25) so weak
    models (e.g. GPT 5.6 Luna) that repeatedly batch multiple command blocks get many
    chances to recover to a single valid action before the run is aborted."""
    output_path: Path | None = None
    """Save the trajectory to this path."""
    format_error_log_path: Path | None = None
    """Append each rejected (FormatError) model response here as JSONL, for bad-example
    mining and manual investigation. If None, defaults to <output_path dir>/format_errors.jsonl."""
    context_compression: bool = False
    """Send the model a compacted view of the history (see agents/context_manager.py) instead of the
    full transcript. self.messages always keeps the full transcript."""
    keep_recent_turns: int = 10
    """Turns kept verbatim at the end of the view."""
    mid_turns: int = 25
    """Turns before the recent window that are compressed but kept; older ones become one-line summaries."""
    compact_threshold_tokens: int = 30000
    """Compact when the last request's prompt exceeded this many tokens."""
    min_turns_between_compactions: int = 10
    """Keep the view append-only for at least this many turns after a compaction (prompt-cache friendly)."""
    context_watch_dir: str = "/app"
    """Directory probed after every action for modified files (drives stale-read invalidation)."""
    context_log_path: Path | None = None
    """Per-request JSONL log of full vs. sent context size. Defaults to <output_path dir>/context_log.jsonl."""


class DefaultAgent:
    def __init__(self, model: Model, env: Environment, *, config_class: type = AgentConfig, **kwargs):
        """See the `AgentConfig` class for permitted keyword arguments."""
        self.config = config_class(**kwargs)
        self.messages: list[dict] = []
        self.model = model
        self.env = env
        self.extra_template_vars = {}
        self.logger = logging.getLogger("agent")
        self.cost = 0.0
        self.n_calls = 0
        self.n_consecutive_format_errors = 0
        self.brian_coach = BudgetCoach.from_spec()
        self._start_time = time.time()
        self.ctx = ContextManager(
            keep_recent_turns=self.config.keep_recent_turns,
            mid_turns=self.config.mid_turns,
            compact_threshold_tokens=self.config.compact_threshold_tokens,
            min_turns_between_compactions=self.config.min_turns_between_compactions,
            watch_dir=self.config.context_watch_dir,
        )

    def get_template_vars(self, **kwargs) -> dict:
        return recursive_merge(
            self.config.model_dump(),
            self.env.get_template_vars(),
            self.model.get_template_vars(),
            {
                "n_model_calls": self.n_calls,
                "model_cost": self.cost,
                "elapsed_seconds": int(time.time() - self._start_time),
            },
            self.extra_template_vars,
            kwargs,
        )

    def _render_template(self, template: str) -> str:
        return Template(template, undefined=StrictUndefined).render(**self.get_template_vars())

    def add_messages(self, *messages: dict) -> list[dict]:
        self.logger.debug(messages)  # set log level to debug to see
        self.messages.extend(messages)
        return list(messages)

    def handle_uncaught_exception(self, e: Exception) -> list[dict]:
        return self.add_messages(
            self.model.format_message(
                role="exit",
                content=str(e),
                extra={
                    "exit_status": type(e).__name__,
                    "submission": "",
                    "exception_str": str(e),
                    "traceback": traceback.format_exc(),
                },
            )
        )

    def run(self, task: str = "", **kwargs) -> dict:
        """Run step() until agent is finished. Returns dictionary with exit_status, submission keys."""
        self.extra_template_vars |= {"task": task, **kwargs}
        self.messages = []
        self.add_messages(
            self.model.format_message(role="system", content=self._render_template(self.config.system_template)),
            self.model.format_message(role="user", content=self._render_template(self.config.instance_template)),
        )
        if self.config.context_compression:
            self.env.execute({"command": f"touch {self.PROBE_MARK}"})
        while True:
            try:
                self.step()
                self.n_consecutive_format_errors = 0  # reset on any clean step
            except FormatError as e:
                # The call was billed before parsing failed, so query() never got to charge it.
                self.cost += e.messages[0].get("extra", {}).get("cost", 0.0)
                self._log_format_error(e)  # persist the raw bad request for later inspection
                self.n_consecutive_format_errors += 1
                if 0 < self.config.max_consecutive_format_errors <= self.n_consecutive_format_errors:
                    self.add_messages(
                        *e.messages,
                        {
                            "role": "exit",
                            "content": "RepeatedFormatError",
                            "extra": {"exit_status": "RepeatedFormatError", "submission": ""},
                        },
                    )
                else:
                    self.add_messages(*e.messages)
            except InterruptAgentFlow as e:
                self.add_messages(*e.messages)
            except Exception as e:
                self.handle_uncaught_exception(e)
                raise
            finally:
                self.save(self.config.output_path)
            if self.messages[-1].get("role") == "exit":
                break
        return self.messages[-1].get("extra", {})

    def _log_format_error(self, e: FormatError) -> None:
        # AIDEV-NOTE: persist each rejected model response (raw "bad request") for
        # bad-example mining and manual investigation -- it is otherwise dropped from
        # the saved trajectory. One JSON object per line: timestamp, step, n_actions, response.
        path = self.config.format_error_log_path
        if path is None:
            if self.config.output_path is None:
                return
            path = Path(self.config.output_path).parent / "format_errors.jsonl"
        extra = e.messages[0].get("extra", {}) if e.messages else {}
        record = {
            "timestamp": time.time(),
            "n_calls": self.n_calls,
            "n_actions": extra.get("n_actions"),
            "model_response": extra.get("model_response", ""),
        }
        try:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            # Logging a bad request must never abort the run.
            self.logger.warning("Could not write format-error log to %s", path)

    def step(self) -> list[dict]:
        """Query the LM, execute actions."""
        message = self.query()
        if self.brian_coach is not None:
            blocked = self.brian_coach.guard_check_source(self, message)
            if blocked is not None:
                return blocked
        try:
            return self.execute_actions(message)
        except Submitted:
            if self.brian_coach is not None:
                deferred = self.brian_coach.review(self)
                if deferred is not None:
                    return deferred
            raise

    def query(self) -> dict:
        """Query the model and return model messages. Override to add hooks."""
        if 0 < self.config.step_limit <= self.n_calls or 0 < self.config.cost_limit <= self.cost:
            raise LimitsExceeded(
                {
                    "role": "exit",
                    "content": "LimitsExceeded",
                    "extra": {"exit_status": "LimitsExceeded", "submission": ""},
                }
            )
        if 0 < self.config.wall_time_limit_seconds <= int(time.time() - self._start_time):
            raise TimeExceeded(
                {
                    "role": "exit",
                    "content": "TimeExceeded",
                    "extra": {"exit_status": "TimeExceeded", "submission": ""},
                }
            )
        if self.brian_coach is not None:
            self.brian_coach.announce_phase(self)
        self.n_calls += 1
        message = self.model.query(self._context_for_model())
        self.cost += message.get("extra", {}).get("cost", 0.0)
        self.add_messages(message)
        return message

    def execute_actions(self, message: dict) -> list[dict]:
        """Execute actions in message, add observation messages, return them."""
        outputs = [self.env.execute(action) for action in message.get("extra", {}).get("actions", [])]
        self._attach_changed_files(outputs)
        return self.add_messages(*self.model.format_observation_messages(message, outputs, self.get_template_vars()))

    PROBE_MARK = "/tmp/.mswea_ctx_mark"

    def _attach_changed_files(self, outputs: list[dict]) -> None:
        if self.config.context_compression and outputs:
            outputs[-1].setdefault("extra", {})["changed_files"] = self._probe_changed_files()

    def _probe_changed_files(self) -> list[str]:
        """Files under context_watch_dir modified since the previous probe (never shown to the model)."""
        d, mark = self.config.context_watch_dir, self.PROBE_MARK
        cmd = (
            f"[ -e {mark} ] && find {d} \\( -name node_modules -o -name .git -o -name __pycache__ \\) -prune "
            f"-o -type f -newer {mark} -print 2>/dev/null | head -300; touch {mark}"
        )
        out = self.env.execute({"command": cmd}).get("output", "")
        return [line.strip() for line in out.splitlines() if line.startswith("/")]

    def _context_for_model(self) -> list[dict]:
        if not self.config.context_compression:
            return self.messages
        view, compacted = self.ctx.build_view(self.messages)
        self._log_context(view, compacted)
        return view

    def _log_context(self, view: list[dict], compacted: bool) -> None:
        base = self.config.output_path and Path(self.config.output_path).parent
        path = self.config.context_log_path or (base and base / "context_log.jsonl")
        if not path:
            return
        full = sum(len(str(m.get("content") or "")) for m in self.messages)
        sent = sum(len(str(m.get("content") or "")) for m in view)
        record = {
            "timestamp": time.time(),
            "n_calls": self.n_calls,
            "n_messages": len(self.messages),
            "n_view_messages": len(view),
            "full_chars": full,
            "sent_chars": sent,
            "compacted": compacted,
            "n_compactions": self.ctx.n_compactions,
            "boundary": self.ctx.boundary,
        }
        try:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(json.dumps(record) + "\n")
            if compacted:
                snap = path.parent / "context_snapshots" / f"compaction_{self.ctx.n_compactions:03d}.json"
                snap.parent.mkdir(parents=True, exist_ok=True)
                snap.write_text(json.dumps({"n_calls": self.n_calls, "rules_chars": self.ctx.last_rule_chars, "view": view}, indent=1))
        except OSError:
            self.logger.warning("Could not write context log to %s", path)

    def serialize(self, *extra_dicts) -> dict:
        """Serialize agent state to a json-compatible nested dictionary for saving."""
        last_message = self.messages[-1] if self.messages else {}
        last_extra = last_message.get("extra", {})
        agent_data = {
            "info": {
                "model_stats": {
                    "instance_cost": self.cost,
                    "api_calls": self.n_calls,
                },
                "config": {
                    "agent": self.config.model_dump(mode="json"),
                    "agent_type": f"{self.__class__.__module__}.{self.__class__.__name__}",
                },
                "mini_version": __version__,
                "context_stats": {
                    "enabled": self.config.context_compression,
                    "n_compactions": self.ctx.n_compactions,
                    "boundary": self.ctx.boundary,
                    "last_compaction_rules_chars": self.ctx.last_rule_chars,
                    "est_tokens_saved": self.ctx.tokens_saved_est,
                },
                "exit_status": last_extra.get("exit_status", ""),
                "submission": last_extra.get("submission", ""),
            },
            "messages": self.messages,
            "trajectory_format": "mini-swe-agent-1.1",
        }
        return recursive_merge(agent_data, self.model.serialize(), self.env.serialize(), *extra_dicts)

    def save(self, path: Path | None, *extra_dicts) -> dict:
        """Save the trajectory of the agent to a file if path is given. Returns full serialized data.
        You can pass additional dictionaries with extra data to be (recursively) merged into the output data.
        """
        data = self.serialize(*extra_dicts)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2))
        return data
