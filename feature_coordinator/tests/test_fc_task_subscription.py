"""Issue #100: Task Execution recognizes Claude Code subscription limits with the shared classifier.

No model, no subscription use, deterministic clocks. Layers:

  * the runner — the REAL native (and bwrap) runner runs the fake `claude` CLI, which prints PR #97's recorded limit
    envelope (fc_fake_agent `limit`): `details["subscription_limit"]` (subscription_limit.claude_stream_limit) only
    when the CLI's own failure decides the run, never for text the model wrote;
  * the workflow — a Claude Code CLI run that did not succeed is recorded as `subscription-evidence`;
  * the policy — autonomy.classify / launch_evidence: only THIS launch's evidence (after its `worker-agent-started`),
    from the runner the service started, on Claude Code; critical, gate, timeout and cancellation outcomes first;
  * the service (in-process, simulated clock) — the EXISTING persistent wait and budgets: restart, settlement after a
    crash, no early or duplicate launch, continuation from the checkpoint, pause, stop, bounded rechecks and the
    launch budget; Codex and in-process runners keep the legacy text heuristics.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access,too-many-lines

from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from feature_coordinator.autonomy import (
    CANCELLED,
    CRITICAL,
    SUBSCRIPTION,
    TRANSIENT,
    UNKNOWN,
    VALIDATION,
    Scheduling,
    apply_outcome,
    classify,
    iso,
    launch_evidence,
    load_scheduling,
    reports_limits,
    write_control,
)
from feature_coordinator.config import ProjectConfig, default_config
from feature_coordinator.demo import RecordingGates, build_coordinator
from feature_coordinator.launchers import ClaudeCodeLauncher, RealCliRunner, claude_run_limit, run_context
from feature_coordinator.model import TaskState, utc_now
from feature_coordinator.native_backend import NativeCliRunner
from feature_coordinator.native_hardening import NativeHardening
from feature_coordinator.operations import SELF_TEST_FILES, build_runners
from feature_coordinator.demo import init_demo_repo
from feature_coordinator.paths import PathPolicy, ScopedWorkspace
from feature_coordinator.runners import RunRequest, RunResult
from feature_coordinator.service import WorkerService
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_limit import LIMIT_DETAIL, TASK_EVIDENCE_EVENT, SubscriptionLimit
from feature_coordinator.workflow import FeatureSpec, TaskSpec

from fc_helpers import actions_prompt, config_with_agents, fake_broker_factory, install_fake_agent
from test_fc_autonomy import STEPS, T0, Rig, autonomous, fail, last_state, long_waits, state_is, task_with
from test_fc_subscription_recovery import NOTICE as PR97_NOTICE, RESET as PR97_RESET, pr97_events

NOTICE = "You've hit your 5-hour limit · resets 1:50pm (Europe/Sofia)"
RESET = T0 + 7200                      # what the CLI's resetsAt says, relative to the simulated clock
RETRY = RESET + 60                     # Issue #102: the task policy retries 60 s after a reliable reset (as the review)
SOFIA = ZoneInfo("Europe/Sofia")
TASK = "w4.api"


def limit_dict(reset: float | None = RESET, *, text: str = NOTICE, kind: str = "five_hour",
               source: str = "cli-epoch") -> dict[str, Any]:
    return SubscriptionLimit(text, kind, reset, source if reset is not None else "", ("result.api_error",)).to_dict()


def limited(reset: float | None = RESET, **kwargs: Any) -> RunResult:
    """What the native runner returns for PR #97's envelope (the runner tests below prove that shape)."""
    return RunResult("claude", "failed", error=f"runner exit 1: {kwargs.get('text', NOTICE)}",
                     details={LIMIT_DETAIL: limit_dict(reset, **kwargs)})


def cli_rig(repo: Path, state_dir: Path, *, config: Any = None, plan: dict | None = None) -> Rig:
    """The autonomy rig whose Backend runner is a Claude Code CLI runner (its verdicts are recorded)."""
    rig = Rig(repo, state_dir, config=config or long_waits(), plan={"backend": plan or {}})
    rig.coord.runners["backend"].reports_limits = True
    return rig


def times(rig: Rig) -> list[float]:
    return [t for _key, t in rig.log]


# -- 1. the policy: classify / launch_evidence ---------------------------------------------------------------------

def started(*, task: str = "f.a", agent: str = "claude", launch: int = 1, structured: bool = True) -> dict[str, Any]:
    """The service's launch marker; *structured*: its runner reports the CLI's verdict (a Claude Code runner)."""
    return {"kind": "worker-agent-started", "task": task, "role": "backend", "agent": agent, "launch": launch,
            "structured": structured}


def evidence(limit: Any = None, *, task: str = "f.a", runner: str = "claude", provider: str = "claude-code",
             status: str = "failed", step: str = "") -> dict[str, Any]:
    return {"kind": TASK_EVIDENCE_EVENT, "task": task, "role": "backend", "runner": runner, "provider": provider,
            "status": status, "step": step, "run": "f.a.20261204", LIMIT_DETAIL: limit}


FAILED_RUN = f"runner failed: runner exit 1: {NOTICE}"


def outcome_of(reason: str, events: list, *, state: TaskState = TaskState.FAILED, run_texts=(), log: str = ""):
    after = task_with(state, reason)
    return classify(after, after, events, exit_code=1, log_text=log, run_texts=run_texts)


def test_the_real_five_hour_limit_waits_until_the_clis_reset() -> None:
    outcome = outcome_of(FAILED_RUN, [started(), evidence(limit_dict())])
    assert outcome.category == SUBSCRIPTION and outcome.retry_at == RESET
    assert outcome.reason == (f"Claude Code reported a subscription usage limit (five_hour): {NOTICE}; "
                              f"reset {iso(RESET)} (cli-epoch)")
    assert SubscriptionLimit.from_dict(outcome.evidence[LIMIT_DETAIL]).reset_at == RESET
    rec = Scheduling(id="f.a", feature_id="f")
    actions = apply_outcome(rec, task_with(TaskState.FAILED, FAILED_RUN), outcome, default_config().worker, T0, 1)
    assert actions["ready"] and rec.next_attempt_at == RETRY and rec.waiting["category"] == SUBSCRIPTION
    assert rec.waiting["reason"].endswith("(reset time reported by the CLI)") and NOTICE in rec.waiting["reason"]


def test_a_missing_reset_waits_the_existing_conservative_interval() -> None:
    outcome = outcome_of(FAILED_RUN, [started(), evidence(limit_dict(None))])
    assert outcome.category == SUBSCRIPTION and outcome.retry_at is None and outcome.reason.endswith("no reset time")
    rec, worker = Scheduling(id="f.a", feature_id="f"), default_config().worker
    apply_outcome(rec, task_with(TaskState.FAILED, FAILED_RUN), outcome, worker, T0, 1)
    assert rec.next_attempt_at == T0 + worker.subscription_recheck_interval_seconds == T0 + 900
    assert rec.waiting["reason"].endswith("(no reliable reset time: conservative recheck)")


@pytest.mark.parametrize("events,launch", [
    ([evidence(limit_dict()), started(launch=2), evidence(None)], None),  # an earlier launch's limit
    ([evidence(limit_dict()), started(launch=2)], None),  # an earlier launch's limit; this one recorded nothing
    ([started(), evidence(limit_dict(), runner="other-claude")], None),  # a runner the service did not start
    ([started(), evidence(limit_dict(), provider="codex")], None),  # another provider
    ([started(), evidence(limit_dict(), task="f.b")], None),  # another task's run
    ([started(), evidence({**limit_dict(), "reset_at": "soon"})], None),  # a malformed limit
    ([started(), {**evidence(limit_dict()), "provider": None, "task": None}], None),  # a malformed event
    ([started(), evidence(None)], None),  # the CLI reported no limit
    ([started(), evidence(limit_dict(), status="rejected")], None),  # not a failed run
    ([evidence(limit_dict())], None),  # no launch marker: nothing is this launch's
    ([started(structured=False), evidence(limit_dict())], None),  # the service did not start a Claude Code runner
    ([started(), evidence(limit_dict()), evidence(limit_dict())], None),  # more than one verdict: never guessed
    ([started(), evidence(limit_dict()), started()], None),  # the marker again after it: no longer this launch's
    ([started(launch=1), evidence(limit_dict())], 2),  # launch 2's own marker is missing
    ([started(launch=1), started(launch=2), evidence(limit_dict())], 1),  # recorded after a later launch's marker
], ids=["stale", "stale-only", "runner", "provider", "task", "malformed", "malformed-event", "none", "rejected",
        "no-marker", "unstructured-marker", "duplicated-evidence", "duplicated-marker", "missing-marker",
        "later-marker"])
def test_only_this_launchs_own_evidence_is_a_limit(events: list, launch: int | None) -> None:
    assert launch_evidence(events, FAILED_RUN, launch) == (True, None)  # structured: no text is read either
    after = task_with(TaskState.FAILED, FAILED_RUN)
    assert classify(after, after, events, exit_code=1, launch=launch).category == UNKNOWN
    assert launch_evidence([started(), evidence(limit_dict())], FAILED_RUN)[1] is not None  # the control
    assert launch_evidence([started(launch=2), started(launch=2), evidence(limit_dict())], FAILED_RUN, 2)[1] is not None


@pytest.mark.parametrize("events,launch", [
    ([started()], 1),  # the evidence event is missing (the launch was cut short after its run, or it was lost)
    ([started(), evidence({"message": "usage limit reached"})], 1),  # a malformed limit
    ([started(), {"kind": TASK_EVIDENCE_EVENT}], 1),  # an evidence event without its fields
    ([evidence(None)], 1),  # the launch marker is missing
    ([started(launch=1), evidence(limit_dict())], 2),  # launch 2's own marker is missing
], ids=["missing", "malformed-limit", "malformed-event", "no-marker", "foreign-marker"])
def test_a_claude_code_launch_without_usable_evidence_never_falls_back_to_text(events: list, launch: int) -> None:
    """Missing, malformed or unbound evidence of a Claude Code launch: UNKNOWN (an operator decides), never the W4
    text patterns over the failure, the agents' output or a runner-unavailable error."""
    legacy = f"runner failed: runner exit 1: Claude AI usage limit reached|{int(RESET)}"
    for reason, run_texts in ((legacy, ()), ("runner failed: runner exit 1: x", ("You've hit your usage limit",))):
        after = task_with(TaskState.FAILED, reason)
        assert classify(after, after, events, exit_code=1, run_texts=run_texts, launch=launch).category == UNKNOWN
    ready = task_with(TaskState.READY, "")
    unavailable = [*events, {"kind": "runner-unavailable", "error": "usage limit reached"}]
    assert classify(ready, ready, unavailable, exit_code=1, run_texts=["usage limit reached"],
                    launch=launch).category == UNKNOWN


@pytest.mark.parametrize("reason,category", [
    ("runner failed at step 'service': runner exit 1: something nobody anticipated", UNKNOWN),  # another step's run
    ("runner failed at step 'service': OSError: disk full", UNKNOWN),  # not the CLI's failure
    ("commit refused at step 'models': scope violation", CRITICAL),  # the step's own commit
    ("runner failed: runner exit 1: something nobody anticipated", UNKNOWN),  # not a step's failure
    (f"runner failed at step 'models': runner exit 1: {NOTICE}", SUBSCRIPTION),  # the control: that step's failure
], ids=["later-step", "not-cli", "commit", "whole-task", "control"])
def test_an_earlier_runs_limit_never_classifies_a_later_failure_of_the_launch(reason: str, category: str) -> None:
    """Step 'models' recorded a valid limit; the launch's failure is another one: never that limit (the evidence is
    bound to the failing step, and to exactly one verdict after the launch's marker)."""
    events = [started(), evidence(limit_dict(), step="models")]
    after = task_with(TaskState.FAILED, reason)
    assert classify(after, after, events, exit_code=1, launch=1).category == category
    both = [*events, evidence(None, step="service")]  # a later run's own verdict follows it
    assert classify(after, after, both, exit_code=1, launch=1).category in (UNKNOWN, CRITICAL)


def test_without_structured_evidence_the_legacy_text_heuristics_are_unchanged() -> None:
    """Codex and the in-process runners record no evidence: the W4 patterns still apply (also after a marker)."""
    legacy = "runner failed: runner exit 1: Claude AI usage limit reached|1900003600"
    for events in ([], [started(agent="codex", structured=False)]):
        outcome = outcome_of(legacy, events)
        assert (outcome.category, outcome.retry_at) == (SUBSCRIPTION, 1_900_003_600.0)
        assert outcome_of("runner failed: x", events, run_texts=["You've hit your usage limit"]).category \
            == SUBSCRIPTION
    assert outcome_of("", [started(agent="codex", structured=False),
                           {"kind": "runner-unavailable", "error": "usage limit reached"}],
                      state=TaskState.READY).category == SUBSCRIPTION


@pytest.mark.parametrize("reason,run_texts", [
    ("runner failed: runner exit 1: Claude AI usage limit reached|1900003600", ()),  # the result text (model's)
    ("runner failed: runner exit 1: something nobody anticipated", ("You've hit your usage limit",)),  # earlier step
    (f"runner failed: runner exit 1: {NOTICE}", ()),  # the notice without the CLI's envelope
], ids=["result-text", "earlier-run-text", "notice-text"])
def test_with_structured_evidence_model_text_is_never_a_limit(reason: str, run_texts: tuple) -> None:
    outcome = outcome_of(reason, [started(), evidence(None)], run_texts=run_texts)
    assert outcome.category == UNKNOWN, outcome
    unavailable = outcome_of("", [started(), evidence(None, status="unavailable"),
                                  {"kind": "runner-unavailable", "error": "usage limit reached"}],
                             state=TaskState.READY, run_texts=run_texts)
    assert unavailable.category == UNKNOWN, unavailable  # a CLI that did not run reported no limit


@pytest.mark.parametrize("state,reason,events_extra,log,category", [
    (TaskState.FAILED, "gates failed: ['backend-tests']", [], "", VALIDATION),
    (TaskState.FAILED, "gates could not run: ['backend-tests'] (bwrap blocked)", [], "", CRITICAL),
    (TaskState.FAILED, "runner failed: runner exit 1: Invalid API key · Please run /login", [], "", CRITICAL),
    (TaskState.FAILED, "runner failed: Claude Code used an API key (ANTHROPIC_API_KEY), not the subscription", [], "",
     CRITICAL),
    (TaskState.FAILED, "model substitution: requested 'opus', Claude Code reported 'claude-sonnet-5'", [], "",
     CRITICAL),
    (TaskState.FAILED, "runner rejected: changed paths the role may not write", [], "", CRITICAL),
    (TaskState.FAILED, "commit refused: scope violation", [], "", CRITICAL),
    (TaskState.FAILED, "runner timed out: runner timeout after 3600s", [], "", TRANSIENT),
    (TaskState.FAILED, "runner failed: native hardening: Claude Code offered tools ['Bash']", [], "", UNKNOWN),
    (TaskState.NEEDS_HUMAN, "result not accepted: the approved Issue changed", [], "", CRITICAL),
    (TaskState.READY, "", [{"kind": "run-cancelled", "error": "worker service stop"}], "", CANCELLED),
    (TaskState.READY, "", [{"kind": "runner-unavailable", "error": "subscription authentication: API key"}], "",
     CRITICAL),
    (TaskState.READY, "", [], "error: workspace check failed: identity mismatch", CRITICAL),
], ids=["gates", "gates-not-run", "auth", "api-key", "substitution", "rejected", "commit", "timeout", "hardening",
        "approval", "cancelled", "auth-unavailable", "workspace"])
def test_a_limit_never_outranks_a_critical_gate_timeout_or_cancellation(state, reason, events_extra, log,
                                                                         category) -> None:
    events = [started(), evidence(limit_dict()), *events_extra]  # even a recorded limit of THIS launch
    assert outcome_of(reason, events, state=state, log=log).category == category


def test_the_watchdog_outranks_a_reported_limit(repo: Path, state_dir: Path) -> None:
    """A launch the watchdog stopped is a transient failure, whatever it reported on the way out."""
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))

    class Hung(WorkerService):  # pylint: disable=too-few-public-methods
        """The service, its watchdog having decided that the launch hung."""

        def _watch(self, task, handle, launch):  # the launch ends normally; the watchdog had decided it hung
            code, tags, _decision = super()._watch(task, handle, launch)
            return code, tags, {"decision": "hung-launch", "heartbeat_age": 9999.0}
    Hung(rig.config, rig.coord.root, rig.coord.store.root, coord=rig.coord, spawn=rig.spawn, clock=rig.clock,
         idle_sleep=rig.clock.sleep, poll_sleep=lambda _s: None, echo=rig.out.append, max_cycles=10,
         stop_when=state_is("WAITING")).run()
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [TRANSIENT] and rec.waiting["category"] == TRANSIENT
    assert "watchdog" in rec.history[0]["reason"] and rec.attempts == {TRANSIENT: 1}


# -- 2. the runner: the real native runner and the fake `claude` CLI --------------------------------------------------

@pytest.fixture
def repo3(tmp_path: Path) -> Path:
    path = tmp_path / "repo3"
    init_demo_repo(path, SELF_TEST_FILES)
    return path


def run_native(repo: Path, config: ProjectConfig, actions: list, tmp: Path, role: str = "backend") -> RunResult:
    runner = NativeCliRunner(config.provider_for(role), config)  # type: ignore[arg-type]
    request = RunRequest(f"i100.{role}", role, actions_prompt(actions), ScopedWorkspace(PathPolicy(repo, config), role),
                         context=run_context(tmp / "runs", f"i100.{role}"))
    return runner.run(request)


def test_the_native_runner_reports_pr97s_limit_from_the_clis_envelope(repo3: Path, agent_config: ProjectConfig,
                                                                      tmp_path: Path, fake_home: Path) -> None:
    del fake_home
    result = run_native(repo3, agent_config, [{"do": "limit", "epoch": int(PR97_RESET), "text": PR97_NOTICE}],
                        tmp_path)
    assert (result.status, result.error) == ("failed", f"runner exit 1: {PR97_NOTICE}")
    assert result.details[LIMIT_DETAIL] == {"message": PR97_NOTICE, "limit_type": "five_hour",
                                            "reset_at": PR97_RESET, "reset_source": "cli-epoch",
                                            "evidence": ["result.api_error", "assistant.api_error"]}
    assert NativeCliRunner(agent_config.provider_for("backend"), agent_config).reports_limits  # type: ignore[arg-type]
    assert not NativeCliRunner(agent_config.provider_for("frontend"), agent_config).reports_limits  # type: ignore


def test_the_native_runner_reads_a_human_readable_reset_in_its_time_zone(repo3: Path, agent_config: ProjectConfig,
                                                                         tmp_path: Path, fake_home: Path) -> None:
    del fake_home
    result = run_native(repo3, agent_config, [{"do": "limit", "text": NOTICE, "timestamp": "2026-12-04T09:20:00Z"}],
                        tmp_path)  # 11:20 in Sofia: the reset is 13:50 the same day
    limit = SubscriptionLimit.from_dict(result.details[LIMIT_DETAIL])
    assert limit is not None and limit.reset_source == "cli-text"
    assert limit.reset_at == datetime(2026, 12, 4, 13, 50, tzinfo=SOFIA).timestamp()


@pytest.mark.parametrize("text,stamp", [
    (NOTICE, "2026-12-04T12:00:00Z"),  # 14:00 in Sofia: "1:50pm" has just passed — a rounded display, ambiguous
    ("You've hit your 5-hour limit", "2026-12-04T09:20:00Z"),  # no reset in the notice
    ("You've hit your 5-hour limit · resets 1:50pm (Mars/Olympus)", "2026-12-04T09:20:00Z"),  # unknown time zone
], ids=["just-passed", "no-reset", "unknown-zone"])
def test_an_ambiguous_or_missing_reset_is_a_limit_without_a_reset_time(text: str, stamp: str, repo3: Path,
                                                                       agent_config: ProjectConfig, tmp_path: Path,
                                                                       fake_home: Path) -> None:
    del fake_home
    result = run_native(repo3, agent_config, [{"do": "limit", "text": text, "timestamp": stamp}], tmp_path)
    limit = SubscriptionLimit.from_dict(result.details[LIMIT_DETAIL])
    assert limit is not None and (limit.reset_at, limit.reset_source) == (None, "")
    outcome = outcome_of(f"runner failed: {result.error}", [started(), evidence(limit.to_dict())])
    assert outcome.category == SUBSCRIPTION and outcome.retry_at is None  # → the conservative recheck interval


def test_an_older_cli_without_api_error_is_recognized_by_its_corroborated_notice(
        repo3: Path, agent_config: ProjectConfig, tmp_path: Path, fake_home: Path) -> None:
    del fake_home
    result = run_native(repo3, agent_config, [{"do": "limit", "api_error": False, "epoch": int(PR97_RESET),
                                               "text": PR97_NOTICE}], tmp_path)
    assert result.details[LIMIT_DETAIL]["evidence"] == ["result.text+rate_limit_event",
                                                        "result.text+synthetic_message"]


@pytest.mark.parametrize("actions,status", [
    ([{"do": "exit", "code": 1, "message": NOTICE, "is_error": False}], "failed"),  # the model SAID it, exit 1
    ([{"do": "exit", "code": 1, "message": NOTICE}], "failed"),  # an error result without the CLI's envelope
    ([{"do": "exit", "code": 0, "message": NOTICE, "is_error": False}], "completed"),  # a final message, success
    ([{"do": "limit", "api_error": "authentication_error", "status": 401, "type": "authentication_error",
       "rate_event": False, "text": "Invalid API key · Please run /login"}], "failed"),
    ([{"do": "limit", "api_error": "rate_limit_error", "rate_event": False,
       "text": "API Error: Rate limit reached"}], "failed"),  # an ordinary 429: not the subscription
    ([{"do": "limit", "api_error": "overloaded_error", "status": 529, "type": "overloaded_error", "rate_event": False,
       "text": "API Error: Overloaded"}], "failed"),
], ids=["model-text", "uncorroborated", "success", "authentication", "rate-limit-429", "overloaded"])
def test_text_and_other_api_errors_are_never_a_limit(actions: list, status: str, repo3: Path,
                                                      agent_config: ProjectConfig, tmp_path: Path,
                                                      fake_home: Path) -> None:
    del fake_home
    result = run_native(repo3, agent_config, actions, tmp_path)
    assert result.status == status and LIMIT_DETAIL not in result.details


def test_a_rejected_run_reports_no_limit(repo3: Path, agent_config: ProjectConfig, tmp_path: Path,
                                         fake_home: Path) -> None:
    del fake_home  # the agent wrote outside its role's paths, then the subscription ran out: the rejection decides
    result = run_native(repo3, agent_config, [{"do": "write", "path": "frontend/src/x.ts", "text": "x\n"},
                                              {"do": "limit", "epoch": int(PR97_RESET)}], tmp_path)
    assert result.status == "rejected" and LIMIT_DETAIL not in result.details


def test_the_hardening_verdict_drops_a_reported_limit(tmp_path: Path, agent_config: ProjectConfig) -> None:
    config = dataclasses.replace(agent_config, runtime=dataclasses.replace(
        agent_config.runtime, native_hardening=NativeHardening(enabled=True)))
    runner = NativeCliRunner(config.provider_for("backend"), config)  # type: ignore[arg-type]
    (tmp_path / "stdout.jsonl").write_text(json.dumps({"type": "system", "subtype": "init", "tools": ["Bash"],
                                                       "mcp_servers": [], "permissionMode": "acceptEdits"}) + "\n",
                                           encoding="utf-8")
    result = RunResult("claude", "failed", error="runner exit 1: x",
                       details={"run_dir": str(tmp_path), LIMIT_DETAIL: limit_dict()})
    launcher = ClaudeCodeLauncher(config.provider_for("backend"), config, "claude", native=True)  # type: ignore
    judged = runner._judge_hardened(result, launcher, "backend")
    assert judged.error.startswith("native hardening: ") and LIMIT_DETAIL not in judged.details


@pytest.mark.usefixtures("needs_bwrap")
def test_the_bwrap_runner_reports_the_same_limit(repo3: Path, agent_config: ProjectConfig, tmp_path: Path,
                                                 fake_home: Path) -> None:
    del fake_home
    runner = RealCliRunner(agent_config.providers["claude"], agent_config,  # type: ignore[arg-type]
                           broker_factory=fake_broker_factory())
    request = RunRequest("i100.backend", "backend", actions_prompt([{"do": "limit", "epoch": int(PR97_RESET)}]),
                         ScopedWorkspace(PathPolicy(repo3, agent_config), "backend"),
                         context=run_context(tmp_path / "runs", "i100.backend"))
    result = runner.run(request)
    assert runner.reports_limits and result.status == "failed"
    assert result.details[LIMIT_DETAIL]["reset_at"] == PR97_RESET


def test_the_run_limit_is_read_from_the_end_of_the_output_relative_to_its_last_write(tmp_path: Path) -> None:
    stdout = tmp_path / "stdout.jsonl"
    noise = json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5",
                                                         "content": [{"type": "text", "text": "x" * 4000}]}})
    without_synthetic = [e for e in pr97_events(epochs=False, api_error=False) if e.get("type") != "assistant"]
    stdout.write_text("\n".join([noise] * 400 + [json.dumps(e) for e in without_synthetic]) + "\n", encoding="utf-8")
    observed = datetime(2026, 11, 29, 5, 2, 55, tzinfo=ZoneInfo("UTC")).timestamp()
    os.utime(stdout, (observed, observed))  # when the CLI last wrote it: the notice's "10:50am" is relative to that
    assert stdout.stat().st_size > (1 << 20)
    assert claude_run_limit(stdout) == {"message": PR97_NOTICE, "limit_type": "five_hour", "reset_at": PR97_RESET,
                                        "reset_source": "cli-text", "evidence": ["result.text+rate_limit_event"]}
    stdout.write_text("\n".join(json.dumps(e) for e in pr97_events(epochs=False)) + "\n", encoding="utf-8")
    os.utime(stdout, (T0, T0))  # the synthetic message's own timestamp wins over the file's
    assert claude_run_limit(stdout)["reset_at"] == PR97_RESET
    assert claude_run_limit(tmp_path / "missing.jsonl") is None


# -- 3. the workflow: what a launch records ----------------------------------------------------------------------------

def native_coordinator(repo: Path, state_dir: Path, config: ProjectConfig, role: str):
    coord = build_coordinator(repo, state_dir, config=config, gates=RecordingGates())
    coord.runners[role] = NativeCliRunner(config.provider_for(role), config)  # type: ignore[arg-type]
    coord.activate(coord.plan(FeatureSpec("i100", "I100", (TaskSpec("api", role, "API"),))).id)
    return coord


def steer(agent: Path, *sequence: list) -> None:
    Path(f"{agent}.json").write_text(json.dumps({"auth": "subscription", "sequence": list(sequence)}), encoding="utf-8")


def test_the_workflow_records_the_launchs_evidence(repo: Path, state_dir: Path, tmp_path: Path,
                                                   fake_home: Path) -> None:
    del fake_home
    agent = install_fake_agent(tmp_path / "agents")
    steer(agent, [{"do": "limit", "epoch": int(RESET)}])
    coord = native_coordinator(repo, state_dir, config_with_agents(default_config(), agent), "backend")
    assert coord.run_task("i100.api").state is TaskState.FAILED
    [found] = [e for e in coord.store.events() if e["kind"] == TASK_EVIDENCE_EVENT]
    assert {k: found[k] for k in ("task", "role", "runner", "provider", "status", "step")} == {
        "task": "i100.api", "role": "backend", "runner": "claude", "provider": "claude-code", "status": "failed",
        "step": ""}
    assert found[LIMIT_DETAIL]["reset_at"] == RESET and (state_dir / "runs" / found["run"] / "stdout.jsonl").exists()
    reason = coord.store.load_task("i100.api").history[-1].reason
    assert classify(coord.store.load_task("i100.api"), coord.store.load_task("i100.api"),
                    [started(task="i100.api"), *coord.store.events()], exit_code=0).category == SUBSCRIPTION, reason


def test_codex_records_no_evidence_and_keeps_its_heuristics(repo: Path, state_dir: Path, tmp_path: Path,
                                                            fake_home: Path) -> None:
    del fake_home
    agent = install_fake_agent(tmp_path / "agents")
    steer(agent, [{"do": "exit", "code": 1, "message": "You've hit your usage limit"}])
    coord = native_coordinator(repo, state_dir, config_with_agents(default_config(), agent), "frontend")
    assert coord.run_task("i100.api").state is TaskState.FAILED
    assert not [e for e in coord.store.events() if e["kind"] == TASK_EVIDENCE_EVENT]
    task = coord.store.load_task("i100.api")
    events = [started(task="i100.api", agent="codex", structured=False), *coord.store.events()]
    assert classify(task, task, events, exit_code=1).category == SUBSCRIPTION  # unchanged W4 behaviour


def test_a_cancelled_or_timed_out_run_records_no_limit(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [
        RunResult("claude", "cancelled", error="runner cancelled after 3s", details={LIMIT_DETAIL: limit_dict()}),
        RunResult("claude", "timeout", error="runner timeout after 3600s", details={LIMIT_DETAIL: limit_dict()}),
        RunResult("claude", "rejected", error="changed paths", details={LIMIT_DETAIL: limit_dict()})]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=20).run()
    recorded = rig.events(TASK_EVIDENCE_EVENT)
    assert [(e["status"], e[LIMIT_DETAIL]) for e in recorded] == [("cancelled", None), ("timeout", None),
                                                                  ("rejected", None)]
    assert [h["category"] for h in rig.sched(TASK).history] == [CANCELLED, TRANSIENT, CRITICAL]


# -- 4. the service: the existing persistent wait ----------------------------------------------------------------------

def test_the_limit_waits_then_resumes_the_same_task_from_its_checkpoint(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={"w4.api#service": [limited()]})
    rig.activate(TaskSpec("api", "backend", "API", steps=STEPS))
    rig.service(until=state_is("WAITING")).run()
    rec = rig.sched(TASK)
    assert (rec.next_attempt_at, rec.waiting["category"], rec.attempts, rec.launches) == (
        RETRY, SUBSCRIPTION, {SUBSCRIPTION: 1}, 1)
    assert rig.task(TASK).state is TaskState.READY and last_state(rig)[1].startswith(f"next attempt {iso(RETRY)}")
    assert rig.events("worker-subscription-unavailable")[-1]["next_attempt_at"] == iso(RETRY)
    rig.service(until=state_is("AVAILABLE")).run()
    keys = [k for k, _t in rig.log]
    assert keys == ["w4.api#models", "w4.api#service", "w4.api#service", "w4.api#endpoints"]  # models not redone
    assert times(rig)[2] >= RETRY  # never before the reset (and its margin)
    started_events = rig.events("worker-agent-started")  # the same provider and model, never a substitute
    assert {(e["agent"], e["model"]) for e in started_events} == {("claude", rig.config.model_for("backend"))}
    assert rig.task(TASK).state is TaskState.VERIFIED and [h["category"] for h in rig.sched(TASK).history] == [
        SUBSCRIPTION, "success"]


def test_the_wait_survives_a_restart_and_nothing_runs_early_or_twice(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING")).run()
    before = rig.sched(TASK)
    for now in (T0 + 60, RESET - 1):
        rig.clock.now = now
        rig.service(max_cycles=1).run()  # a NEW instance each time, before the retry is due
        after = rig.sched(TASK)
        assert (after.next_attempt_at, after.attempts, after.launches, after.waiting) == (
            before.next_attempt_at, before.attempts, 1, before.waiting)
        assert len(rig.log) == 1 and rig.task(TASK).state is TaskState.READY
    rig.service(until=state_is("AVAILABLE")).run()
    assert len(rig.log) == 2 and times(rig)[1] >= RESET and rig.sched(TASK).launches == 2


@pytest.mark.parametrize("watchdog,category", [(False, SUBSCRIPTION), (True, TRANSIENT)], ids=["crash", "hung"])
def test_a_limit_recorded_before_a_worker_crash_is_settled_after_the_restart(repo: Path, state_dir: Path,
                                                                             watchdog: bool, category: str) -> None:
    """The service died after the launch ended and before it applied the outcome: the next instance settles the
    launch from its durable events — the same wait, no second launch (unless its watchdog had decided it hung)."""
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    store = rig.coord.store
    with store.transaction():  # what the dead instance recorded before it spawned the launch (write-ahead)
        rec = load_scheduling(store, rig.task(TASK))
        rec.launches = 1
        rec.in_flight = {"launch": 1, "instance": "dead", "started_at": utc_now(), "tag": "dead.1", "worker_id": "w"}
        if watchdog:
            rec.in_flight["watchdog"] = {"decision": "hung-launch", "since": utc_now()}
        store.save_record("scheduling", rec)
        store.append_event("worker-agent-started", task=TASK, role="backend", agent="claude", launch=1, model="opus",
                           structured=True)
    rig.spawn(TASK, 1).wait()  # the launch ran to its end
    rig.service(until=lambda service: service.record.state == "WAITING", max_cycles=1).run()  # its startup settles it
    rec = rig.sched(TASK)
    assert rec.in_flight is None and rec.launches == 1 and len(rig.log) == 1
    assert [h["category"] for h in rec.history] == [category] and rec.waiting["category"] == category
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    assert len(rig.log) == 2 and rig.sched(TASK).launches == 2 and times(rig)[1] >= (T0 if watchdog else RESET)


LEGACY_LIMIT = f"Claude AI usage limit reached|{int(RESET)}"  # what the W4 text patterns read as a limit


def in_flight(store: Any, rig: Rig, *markers: dict) -> None:
    """What a dead instance recorded before it spawned launch 1 (write-ahead), with these launch markers."""
    with store.transaction():
        rec = load_scheduling(store, rig.task(TASK))
        rec.launches = 1
        rec.in_flight = {"launch": 1, "instance": "dead", "started_at": utc_now(), "tag": "dead.1", "worker_id": "w"}
        store.save_record("scheduling", rec)
        for marker in markers:
            store.append_event("worker-agent-started", **marker)


MARKER = {"task": TASK, "role": "backend", "agent": "claude", "launch": 1, "model": "opus", "structured": True}


@pytest.mark.parametrize("before,after,category", [
    ([], [], UNKNOWN),  # the marker is missing: the launch's evidence is no one's
    ([MARKER, MARKER], [], SUBSCRIPTION),  # written twice before the spawn: still this launch's
    ([MARKER], [MARKER], UNKNOWN),  # a marker after the run's evidence: it is no longer this launch's
    ([{**MARKER, "launch": 7}], [], UNKNOWN),  # another launch's marker (launch 1 is in flight)
    ([{k: v for k, v in MARKER.items() if k != "structured"}], [], UNKNOWN),  # not marked as a Claude Code runner
], ids=["missing", "duplicated", "duplicated-after", "other-launch", "unstructured"])
def test_a_missing_duplicated_or_foreign_marker_fails_safely_after_a_restart(repo: Path, state_dir: Path,
                                                                             before: list, after: list,
                                                                             category: str) -> None:
    """The launch ran and recorded a limit (in text the W4 patterns also match), then the service died. Without its
    own marker the next instance never waits on that evidence, never reads the text, and never launches again before
    an operator decides; a duplicate written before the spawn changes nothing."""
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(text=LEGACY_LIMIT)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    in_flight(rig.coord.store, rig, *before)
    rig.spawn(TASK, 1).wait()  # the launch ran to its end
    with rig.coord.store.transaction():
        for marker in after:
            rig.coord.store.append_event("worker-agent-started", **marker)
    rig.service(until=lambda s: s.record.state in ("WAITING", "NEEDS_ATTENTION"), max_cycles=1).run()
    rec = rig.sched(TASK)
    assert rec.in_flight is None and rec.launches == 1 and len(rig.log) == 1
    assert [h["category"] for h in rec.history] == [category]
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    if category == SUBSCRIPTION:
        assert len(rig.log) == 2 and times(rig)[1] >= RESET
    else:
        assert len(rig.log) == 1 and rig.sched(TASK).attention["category"] == UNKNOWN
        assert rig.sched(TASK).next_attempt_at is None and rig.task(TASK).state is TaskState.FAILED


def test_a_launch_cut_short_before_its_marker_never_ran_and_runs_once(repo: Path, state_dir: Path) -> None:
    """The service died after its write-ahead and before its marker (so before the spawn): nothing ran, nothing is
    read as a limit; the launch stays counted and the task runs exactly once afterwards."""
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    in_flight(rig.coord.store, rig)
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == ["interrupted", SUBSCRIPTION] and rec.launches == 2
    assert len(rig.log) == 1 and rec.next_attempt_at == RETRY  # one agent run, launch 2's own limit


def test_a_claude_code_launch_whose_evidence_is_lost_needs_an_operator(repo: Path, state_dir: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's evidence event never reached the log: the launch is still structured (its marker), so the failure's
    text — which the W4 patterns read as a limit — is not; an operator decides."""
    rig = cli_rig(repo, state_dir, plan={TASK: [fail(LEGACY_LIMIT)]})
    append = StateStore.append_event  # every store: the launch has its own coordinator
    monkeypatch.setattr(StateStore, "append_event",
                        lambda store, kind, **f: None if kind == TASK_EVIDENCE_EVENT else append(store, kind, **f))
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    assert not rig.events(TASK_EVIDENCE_EVENT)
    assert [e["structured"] for e in rig.events("worker-agent-started")] == [True]
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [UNKNOWN] and rec.next_attempt_at is None and len(rig.log) == 1


def test_unexplained_changes_outside_the_roles_paths_outrank_a_reported_limit(repo: Path, state_dir: Path) -> None:
    """Ownership: a run that hit the limit AND changed another role's files is a critical integrity failure."""
    def foreign(_request: RunRequest) -> RunResult:
        (repo / "frontend/src").mkdir(parents=True, exist_ok=True)
        (repo / "frontend/src/hijack.ts").write_text("export const x = 1\n", encoding="utf-8")
        return limited()
    rig = cli_rig(repo, state_dir, plan={TASK: [foreign]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [CRITICAL] and rec.next_attempt_at is None and len(rig.log) == 1
    assert "unexplained changes outside backend's paths" in json.dumps(rec.attention)


def test_pause_holds_the_resumption_and_resume_continues(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING")).run()
    write_control(rig.coord.store, pause=True)
    rig.clock.now = RESET + 3600
    rig.service(max_cycles=4).run()
    assert len(rig.log) == 1 and last_state(rig)[0] == "PAUSED"  # due, but paused: nothing starts
    write_control(rig.coord.store, pause=False)
    rig.service(until=state_is("AVAILABLE")).run()
    assert len(rig.log) == 2 and rig.task(TASK).state is TaskState.VERIFIED


def test_a_stop_while_waiting_keeps_the_schedule_for_the_next_start(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING")).run()
    rig.clock.now = T0 + 60  # that instance's last idle ran up to the reset: start the next one well before it

    def stop_while_waiting(service: WorkerService) -> bool:
        if service.cycles == 1:  # `worker stop` while this instance waits (a request before a start is discarded)
            write_control(rig.coord.store, stop="graceful")
        return False
    assert rig.service(until=stop_while_waiting, max_cycles=5).run() == 0
    assert len(rig.log) == 1 and rig.sched(TASK).next_attempt_at == RETRY and rig.task(TASK).state is TaskState.READY
    rig.service(until=state_is("AVAILABLE")).run()
    assert len(rig.log) == 2 and rig.task(TASK).state is TaskState.VERIFIED


def test_repeated_limits_wait_for_each_reported_reset(repo: Path, state_dir: Path) -> None:
    later = RESET + 5 * 3600
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(), limited(later)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=30).run()
    assert len(times(rig)) == 3 and RESET <= times(rig)[1] < later <= times(rig)[2]
    rec = rig.sched(TASK)
    assert rec.attempts == {SUBSCRIPTION: 2} and [h["category"] for h in rec.history] == [
        SUBSCRIPTION, SUBSCRIPTION, "success"]


def test_the_default_fallback_is_no_longer_bounded_by_the_launch_budget(repo: Path, state_dir: Path) -> None:
    """Issue #102 (before it, the 10th launch ended the fallback 2.5 h after the first notice): rechecks without
    progress use no ordinary launch; the task's own 36 rechecks end it, 9 h after the first notice."""
    worker = default_config().worker
    assert (worker.subscription_recheck_interval_seconds, worker.subscription_max_rechecks,
            worker.max_launches_per_task) == (900, 36, 10)
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None)] * 40})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=200).run()
    assert times(rig) == [T0 + 900 * n for n in range(37)]  # the first notice and 36 rechecks
    rec = rig.sched(TASK)
    assert rec.attempts == {SUBSCRIPTION: 37} and rec.launches == 37 and rec.exempt == list(range(1, 38))
    assert rec.attention["category"] == SUBSCRIPTION and "beyond 36 rechecks" in rec.attention["reason"]
    assert rec.attention["since"] == iso(T0 + 9 * 3600)


def test_an_explicit_recheck_budget_is_kept(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, config=long_waits(subscription_max_rechecks=16), plan={TASK: [limited(None)] * 30})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=80).run()
    assert times(rig) == [T0 + 900 * n for n in range(17)]  # the first notice and 16 rechecks
    rec = rig.sched(TASK)
    assert rec.attention["category"] == SUBSCRIPTION and rec.attention["since"] == iso(T0 + 4 * 3600)
    assert "beyond 16 rechecks" in rec.attention["reason"]


@pytest.mark.parametrize("change", [{"subscription_enabled": False}, {"retry_enabled": False}],
                         ids=["subscription-off", "retry-off"])
def test_with_the_policy_disabled_a_limit_needs_an_operator(repo: Path, state_dir: Path, change: dict) -> None:
    rig = cli_rig(repo, state_dir, config=long_waits(**change), plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION")).run()
    rig.clock.now = RESET + 86400
    rig.service(max_cycles=3).run()
    rec = rig.sched(TASK)
    assert len(rig.log) == 1 and rec.attention["category"] == SUBSCRIPTION and rec.next_attempt_at is None
    assert rig.task(TASK).state is TaskState.FAILED


def test_a_later_unrelated_failure_is_not_read_as_the_earlier_limit(repo: Path, state_dir: Path) -> None:
    """Launch 1 hit the limit; launch 2 fails for another reason, its run directory next to launch 1's: UNKNOWN."""
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(), fail("something nobody anticipated")]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=20).run()
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [SUBSCRIPTION, UNKNOWN] and rec.attention["category"] == UNKNOWN


def test_model_text_of_an_earlier_step_is_never_read_as_a_limit(repo: Path, state_dir: Path) -> None:
    """Step 1's model wrote the legacy notice as its final message (in its run's stdout.jsonl, which the service reads
    for transient errors); step 2 then fails for an unrelated reason. Before Issue #100 this was a subscription wait."""
    def step_one(request: RunRequest) -> RunResult:
        assert request.context is not None
        (request.context.run_dir / "stdout.jsonl").write_text(json.dumps({
            "type": "result", "subtype": "success", "is_error": False,
            "result": f"Claude AI usage limit reached|{int(RESET)}"}) + "\n", encoding="utf-8")
        return rig.coord.runners["backend"].runner.run(request)
    rig = cli_rig(repo, state_dir, plan={"w4.api#models": [step_one],
                                         "w4.api#service": [fail("something nobody anticipated")]})
    rig.activate(TaskSpec("api", "backend", "API", steps=STEPS))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=20).run()
    assert rig.sched(TASK).attention["category"] == UNKNOWN and rig.sched(TASK).next_attempt_at is None


def test_codex_and_in_process_runners_keep_the_legacy_behaviour(repo: Path, state_dir: Path) -> None:
    rig = Rig(repo, state_dir, config=long_waits(), plan={
        "backend": {TASK: [fail(f"Claude AI usage limit reached|{int(RESET)}")]},
        "frontend": {"w4.view": [fail("You've hit your usage limit")]}})
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("view", "frontend", "View"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=30).run()
    assert not rig.events(TASK_EVIDENCE_EVENT)
    api, view = rig.sched(TASK), rig.sched("w4.view")
    assert [h["category"] for h in api.history] == [SUBSCRIPTION, "success"]
    assert [h["category"] for h in view.history] == [SUBSCRIPTION, "success"]
    assert {e["agent"] for e in rig.events("worker-agent-started") if e["task"] == "w4.view"} == {"codex"}
    assert {e["structured"] for e in rig.events("worker-agent-started")} == {False}  # never marked structured


@pytest.mark.parametrize("backend", ["native-cli", "bwrap"])
def test_only_the_claude_code_cli_runners_are_structured(agent_config: ProjectConfig, backend: str) -> None:
    """The legacy text patterns stay for exactly these: Codex, the OpenAI-compatible runner, a disabled role's runner
    and the in-process runners; the Claude Code runners of both execution backends are judged by their evidence."""
    roles = {**agent_config.roles, "automation": dataclasses.replace(agent_config.roles["automation"], enabled=True)}
    for config in (agent_config, dataclasses.replace(agent_config, roles=roles)):
        config = dataclasses.replace(config, runtime=dataclasses.replace(config.runtime, execution_backend=backend))
        runners = build_runners(config, {}, broker_factory=fake_broker_factory())
        flags = {role: (config.provider_for(role).kind.value, config.role(role).enabled, reports_limits(runner),
                        type(runner).__name__) for role, runner in runners.items()}
        assert all(flag == (kind == "claude-code" and enabled) for kind, enabled, flag, _type in flags.values()), flags
        assert {"claude-code", "codex", "openai-compatible"} == {kind for kind, *_rest in flags.values()}
    assert not reports_limits(Rig.__new__(Rig)) and not reports_limits(SimpleNamespace(reports_limits="yes"))


def test_end_to_end_the_real_native_runner_waits_and_continues(repo: Path, state_dir: Path, tmp_path: Path,
                                                               fake_home: Path) -> None:
    """The real NativeCliRunner, the fake `claude` CLI (PR #97's envelope, then a normal run), the real workflow and
    the autonomous service on a simulated clock: one wait until resetsAt, then the same task, provider and model."""
    del fake_home
    agent = install_fake_agent(tmp_path / "agents")
    steer(agent, [{"do": "limit", "epoch": int(RESET)}],
          [{"do": "write", "path": "backend/src/app.py", "text": "ROUTES = ['/i100']\n"}])
    config = config_with_agents(long_waits(), agent)
    rig = Rig(repo, state_dir, config=config)
    rig.coord.runners["backend"] = NativeCliRunner(config.provider_for("backend"), config)  # type: ignore[arg-type]
    launched_at: list[float] = []

    def spawn(task_id: str, launch: int, env: dict | None = None):
        launched_at.append(rig.clock.now)
        return Rig.spawn(rig, task_id, launch, env)
    rig.spawn = spawn  # type: ignore[method-assign]
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert (rec.next_attempt_at, rec.waiting["category"], rec.launches) == (RETRY, SUBSCRIPTION, 1)
    assert "Claude Code reported a subscription usage limit (five_hour)" in rec.waiting["reason"]
    rig.clock.now = RETRY - 1
    rig.service(max_cycles=1).run()  # a restarted service, one second before the retry
    assert rig.sched(TASK).launches == 1 and launched_at == [T0]
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    assert rig.task(TASK).state is TaskState.VERIFIED and rig.sched(TASK).launches == 2 and launched_at == [T0, RETRY]
    assert rig.sched(TASK).exempt == [1]  # Issue #102: the limited launch changed nothing: no ordinary launch
    assert (repo / "backend/src/app.py").read_text(encoding="utf-8") == "ROUTES = ['/i100']\n"
    assert {(e["agent"], e["model"]) for e in rig.events("worker-agent-started")} == {
        ("claude", config.model_for("backend"))}
    assert Path(f"{agent}.count").read_text(encoding="utf-8") == "2"  # exactly two CLI sessions, never a third


def test_the_autonomous_default_configuration() -> None:
    worker = autonomous().worker  # Issue #102: 36 rechecks (was 16) and a 7-day window; the rest unchanged
    assert (worker.retry_enabled, worker.subscription_enabled, worker.subscription_recheck_interval_seconds,
            worker.subscription_max_rechecks, worker.subscription_max_wait_seconds,
            worker.max_launches_per_task) == (True, True, 900, 36, 604800, 10)
