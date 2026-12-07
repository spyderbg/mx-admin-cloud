"""W4.6.1 (R1): the independent AI reviewer — the Desktop Worker's Claude Code reads ONE Draft PR's diff, with the
approved specification and plan, and answers with structured findings (review_result.py validates them, review.py
decides the outcome, stores it and publishes it).

`ClaudeCodeReviewer` is the W4.5 planner's invocation (planner.py), reused as it is:

  * the environment is the native ALLOWLIST (`native_environment`): no API key, auth token, GitHub token,
    alternative base URL or cloud-provider switch is passed, whatever the operator's shell holds; before the
    request `claude auth status --json` must report the claude.ai subscription (`check_subscription`), else
    the reviewer is UNAVAILABLE — never a silent switch to API billing;
  * NO TOOLS (`--tools ""`), `--permission-mode dontAsk`, `--restricted`, `--strict-mcp-config` (no MCP
    server), `--disable-slash-commands`, `--no-session-persistence`, `--json-schema` for the answer; the
    working directory is an EMPTY directory under the state directory, never the checkout;
  * supervision (deadline, process group, cancellation) is the existing supervisor's.

After the run, everything the stream shows is checked, and a violation REFUSES the run (an ERROR review, never
retried): the `init` event must exist, offer no OPERATIONAL tool and no MCP server, use no API key (`apiKeySource:
none`) and the requested model family; no operational tool use and no permission denial may appear; the empty
working directory must still be empty. Only then is the answer parsed.

Three things are kept apart:

  * OPERATIONAL tools (Bash, Read, Write, Edit, Glob, Grep, MCP tools, anything else): forbidden — offered or used,
    the run is refused;
  * Claude Code's internal STRUCTURED-OUTPUT DELIVERY: narrowly permitted. With `--tools ""` and `--json-schema`,
    Claude Code (2.1.319, seen live) still offers exactly one tool, `StructuredOutput`; the model answers by calling
    it, Claude Code checks the input against the schema, acknowledges it with a tool result and copies it into the
    result event's `structured_output`. It reads, writes and runs nothing. It is accepted only when `--json-schema`
    was requested, when `init` offers it ALONE, as a plain `tool_use` of the main session, and the answer counts
    only when Claude Code accepted exactly one delivery and `structured_output` is that same JSON object
    (`structured_delivery`) — never the result text instead. Calling it proves nothing about the answer: review.py
    still validates it deterministically (review_result.validate_output);
  * GitHub writes: only the trusted coordinator (review.py), never the reviewer.

W4.8.2: a run that FAILED because the subscription is exhausted stays `failed` (the status set is unchanged, so the
W4.7 M4 integration review and older records read it as before); after every check above passed, the limit Claude
Code reported is added as `details["subscription_limit"]` (subscription_limit.claude_stream_limit: only the CLI's
own event fields count, never model text). review.py decides what it means.

Issue #104: with shared availability active, the request carries a Gate (component_availability.py): right after
THIS run's login check and before the CLI starts it admits the attempt for the verified account — or the run returns
`cancelled` with `details["shared_deferral"]` (nothing started; the status set is unchanged, so older code gives the
attempt back too). A foreground run's CLI then carries its own FC_RUN_TAG (a Worker attempt's carries FC_REVIEW_RUN).

What no-tools mode does and does not give: the MODEL cannot read, write or run anything — it only sees the
prompt the coordinator assembled (review_context.py), so it cannot reach the GitHub login, the state directory
or the checkout, and it cannot post a comment, push or merge. The Claude Code PROGRAM itself is not confined:
it runs unsandboxed as the operator (it reads its own login under HOME and talks to its API). This reduces
exposure; it is not OS-level isolation (W1: native hardening, bwrap). The reviewer receives no GitHub
credential, and only trusted coordinator code (review.py) ever writes to GitHub.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol

from .config import ProjectConfig
from .github_api import sanitize
from .launchers import RunnerProbe, probe_runner
from .native_backend import SubscriptionCheck, check_subscription, claude_session_problems, native_environment
from .planner import MAX_RAW, parse_stream, planner_argv
from .providers import CliRunnerProfile, ProviderKind
from .subscription_limit import claude_stream_limit
from .supervisor import supervise

# ok: a parsed answer · unavailable: nothing ran (CLI, login) · cancelled / timeout: the run was stopped ·
# failed: the run produced no usable answer (retryable) · refused: the run broke a rule (never retried)
RESULT_STATUSES = ("ok", "unavailable", "cancelled", "timeout", "failed", "refused")


@dataclass
class ReviewRequest:  # pylint: disable=too-many-instance-attributes
    """One bounded reviewer invocation."""

    key: str
    prompt: str
    schema: Mapping[str, Any]
    run_dir: Path                     # this attempt's own directory (created by the caller's write-ahead step)
    timeout_seconds: float
    heartbeat: Callable[[], None] | None = None
    cancelled: Callable[[], bool] | None = None
    gate: Any = None                  # Issue #104: component_availability.Gate (None: no shared availability check)


@dataclass
class ReviewResult:
    """What one reviewer invocation produced (status: RESULT_STATUSES)."""

    status: str
    output: Any = None
    error: str = ""
    details: dict[str, Any] = field(default_factory=dict)


class Reviewer(Protocol):  # pylint: disable=too-few-public-methods
    """Reviews one PR (tests use fakes; the operator's command uses ClaudeCodeReviewer)."""

    def review(self, request: ReviewRequest) -> ReviewResult:
        """One bounded review request."""


# Claude Code's internal delivery of a `--json-schema` answer (see the module docstring); not an operational tool
STRUCTURED_OUTPUT = "StructuredOutput"
_TOOL_USES = ("tool_use", "server_tool_use", "mcp_tool_use")


def _events(stdout_path: Path) -> list[dict[str, Any]]:
    raw = stdout_path.read_bytes()[:MAX_RAW].decode("utf-8", errors="replace")
    events = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _init(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)


def _blocks(events: list[dict[str, Any]], role: str, kinds: tuple[str, ...]) -> Iterator[tuple[dict, dict]]:
    """(event, content block) of every *role* message block of one of *kinds*."""
    for event in events:
        message = event.get("message") if event.get("type") == role else None
        content = message.get("content") if isinstance(message, dict) else None
        for item in content if isinstance(content, list) else ():
            if isinstance(item, dict) and item.get("type") in kinds:
                yield event, item


def _delivery_call(event: dict[str, Any], item: dict[str, Any]) -> str:
    """The call id when *item* is a StructuredOutput delivery: a plain `tool_use` of the main session with an id
    (not a server or MCP tool use, not a subagent's call); else ''."""
    call = item.get("id")
    if item.get("type") != "tool_use" or item.get("name") != STRUCTURED_OUTPUT or event.get("parent_tool_use_id"):
        return ""
    return call if isinstance(call, str) else ""


def stream_problems(stdout_path: Path, *, structured: bool = False) -> list[str]:
    """Rule violations visible in Claude Code's stream-json output: a missing init event, offered tools or MCP
    servers, any tool use, any tool result, any permission denial. *structured* (`--json-schema` was requested)
    permits only Claude Code's internal StructuredOutput delivery: offered alone, called as a plain `tool_use` of
    the main session, and only those calls may have tool results."""
    events = _events(stdout_path)
    init = _init(events)
    if init is None:
        return ["Claude Code reported no init event: the no-tools session cannot be confirmed"]
    problems = []
    tools = init.get("tools")
    if not isinstance(tools, list) or tools not in ([], [STRUCTURED_OUTPUT] if structured else []):
        problems.append(f"Claude Code offered tools {sanitize(tools, 200)}; the reviewer must have none"
                        + (f" (only the internal {STRUCTURED_OUTPUT} delivery)" if structured else ""))
    if init.get("mcp_servers"):
        problems.append("Claude Code loaded MCP servers; the reviewer must have none")
    delivery = structured and tools == [STRUCTURED_OUTPUT]
    calls = set()
    for event, item in _blocks(events, "assistant", _TOOL_USES):
        call = _delivery_call(event, item) if delivery else ""
        if call:
            calls.add(call)
            continue
        problems.append(f"the reviewer tried to use the tool {sanitize(item.get('name'), 80)!r}")
    for _event, item in _blocks(events, "user", ("tool_result",)):
        if item.get("tool_use_id") not in calls:
            problems.append(f"Claude Code reported the result of a tool call other than {STRUCTURED_OUTPUT}")
    for event in events:
        if event.get("type") == "result" and event.get("permission_denials"):
            problems.append(f"Claude Code denied {len(event['permission_denials'])} permission request(s)")
    return problems


def offers_delivery(stdout_path: Path) -> bool:
    """True when the init event offers the StructuredOutput delivery and nothing else."""
    init = _init(_events(stdout_path))
    return init is not None and init.get("tools") == [STRUCTURED_OUTPUT]


def structured_delivery(stdout_path: Path) -> tuple[Any, str]:
    """(answer, '') or (None, why) for a session whose init offered the StructuredOutput delivery (after
    stream_problems found nothing). The answer counts only when Claude Code acknowledged every call, accepted
    exactly ONE delivery (a tool result that is not an error; a rejected one is Claude Code's own schema retry)
    and the last result event's `structured_output` is that same JSON object — never the result text, never a
    call without that object, never an object without the call. It is not validated here (review.py does)."""
    events = _events(stdout_path)
    calls = [(item.get("id"), item.get("input")) for _e, item in _blocks(events, "assistant", ("tool_use",))
             if item.get("name") == STRUCTURED_OUTPUT]
    acks = {item.get("tool_use_id"): item for _e, item in _blocks(events, "user", ("tool_result",))}
    if not calls:
        return None, f"Claude Code offered {STRUCTURED_OUTPUT} but the reviewer delivered no structured answer"
    if any(call not in acks for call, _input in calls):
        return None, f"a {STRUCTURED_OUTPUT} call has no tool result from Claude Code"
    accepted = [value for call, value in calls if acks[call].get("is_error") is not True]
    if len(accepted) != 1:
        return None, f"Claude Code accepted {len(accepted)} {STRUCTURED_OUTPUT} deliveries; exactly one is required"
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    structured = result.get("structured_output")
    if not isinstance(structured, dict) or not isinstance(accepted[0], dict):
        return None, "the result event carries no structured_output object"
    if structured != accepted[0]:
        return None, f"the result's structured_output is not the accepted {STRUCTURED_OUTPUT} delivery"
    return structured, ""


class ClaudeCodeReviewer:  # pylint: disable=too-few-public-methods
    """The Desktop Worker's reviewer (see the module docstring)."""

    def __init__(self, config: ProjectConfig, *, probe: Callable[[CliRunnerProfile], RunnerProbe] = probe_runner,
                 auth_check: Callable[..., SubscriptionCheck] = check_subscription,
                 run: Callable[..., Any] = supervise, environ: Mapping[str, str] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.cfg = config.github.review
        self._probe, self._auth_check, self._run, self._environ = probe, auth_check, run, environ
        self._clock = clock

    @property
    def model(self) -> str:
        """The model passed to the CLI ('' = the CLI's default)."""
        return "" if self.cfg.model == "default" else self.cfg.model

    def fresh_identity(self) -> str:
        """Issue #104: the verified subscription account of a login check made now ('' : none) — preliminary checks."""
        profile = self.config.providers.get(self.cfg.provider)
        if not isinstance(profile, CliRunnerProfile) or profile.kind is not ProviderKind.CLAUDE_CODE:
            return ""
        probe = self._probe(profile)
        auth = self._auth_check(ProviderKind.CLAUDE_CODE, probe.resolved, native_environment(source=self._environ)) \
            if probe.ok else None
        return str(auth.identity or "") if auth is not None and auth.ok else ""

    def review(self, request: ReviewRequest) -> ReviewResult:  # pylint: disable=too-many-return-statements,too-many-branches
        """One bounded, subscription-only, no-tools review request (see the module docstring)."""
        profile = self.config.providers.get(self.cfg.provider)
        if not isinstance(profile, CliRunnerProfile) or profile.kind is not ProviderKind.CLAUDE_CODE:
            return ReviewResult("unavailable", error=f"provider {self.cfg.provider!r} is not Claude Code")
        probe = self._probe(profile)
        if not probe.ok:
            return ReviewResult("unavailable",
                                error=f"Claude Code is unavailable: {probe.error or probe.missing_flags}")
        env = native_environment(source=self._environ)
        auth = self._auth_check(ProviderKind.CLAUDE_CODE, probe.resolved, env)
        if not auth.ok:
            return ReviewResult("unavailable", error=auth.detail or auth.method, details={"auth": auth.method})
        work = request.run_dir / "empty"  # the reviewer's working directory: empty, outside the checkout
        work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            return ReviewResult("refused", error=f"the reviewer's working directory {work} is not empty")
        prompt = request.run_dir / "prompt.txt"
        prompt.write_text(request.prompt, encoding="utf-8")
        argv = planner_argv(probe.resolved, model=self.model, budget_usd=self.config.runtime.claude_max_budget_usd,
                            schema=request.schema)
        env = {**env, "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        if request.gate is not None:  # Issue #104: THIS run's verified account, right before the CLI starts
            deferral = request.gate.admit(auth, request.run_dir, self.model)
            if deferral:
                return ReviewResult("cancelled", error=deferral, details={"auth": auth.method,
                                                                          "shared_deferral": deferral})
            env = {**env, **request.gate.env}
        stdout = request.run_dir / "stdout.jsonl"
        sup = self._run(argv, cwd=work, env=env, stdout_path=stdout, stderr_path=request.run_dir / "stderr.log",
                        stdin_path=prompt, timeout_seconds=request.timeout_seconds, heartbeat=request.heartbeat,
                        heartbeat_interval=10.0, cancelled=request.cancelled,
                        grace_seconds=self.config.runtime.terminate_grace_seconds)
        details: dict[str, Any] = {"auth": auth.method, "cli_version": probe.version,
                                   "model": self.model or "CLI default", "run_dir": str(request.run_dir),
                                   "status": sup.status, "exit_code": sup.exit_code,
                                   "duration_seconds": round(sup.duration_seconds, 1)}
        written = sorted(p.name for p in work.iterdir()) if work.is_dir() else ["(removed)"]
        if written:
            return ReviewResult("refused", error=f"the reviewer changed its empty working directory: {written[:5]}",
                                details=details)
        if sup.status in ("cancelled", "timeout"):
            return ReviewResult(sup.status, error=f"the reviewer run was {sup.status}", details=details)
        if not stdout.exists():
            return ReviewResult("failed", error="Claude Code produced no output", details=details)
        session, facts = claude_session_problems(stdout, self.model)
        details.update(facts)
        violations = session + stream_problems(stdout, structured="--json-schema" in argv)
        if violations:
            return ReviewResult("refused", error="; ".join(violations), details=details)
        output, result, error = parse_stream(stdout)
        details.update(result)
        if not error and offers_delivery(stdout):  # the answer must be the one accepted delivery, not the text
            output, error = structured_delivery(stdout)
        if error or not sup.ok:
            limit = claude_stream_limit(_events(stdout), observed_at=self._clock())  # W4.8.2
            if limit is not None:
                details["subscription_limit"] = limit.to_dict()
            return ReviewResult("failed", error=error or f"Claude Code exited with {sup.exit_code}", details=details)
        return ReviewResult("ok", output=output, details=details)
