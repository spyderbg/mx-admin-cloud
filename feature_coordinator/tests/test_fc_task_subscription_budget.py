"""Issue #102: Task Execution's independent, persistent subscription recovery budget.

No model, no subscription use, deterministic clocks (the autonomy rig: in-process Worker service, scripted runners, a
simulated clock that only moves when the service idles). Layers:

  * the policy (task_budget, autonomy.apply_outcome): the ordinary charge, the exemption, the recovery window and its
    bounds — 36 rechecks / 9 h without a reliable reset, a reliable reset plus 60 s, the 7-day maximum from the first
    notice; legacy records and configurations;
  * the service: recovery after 5.5 h with the ordinary budget still 10; the ordinary budget still enforced; legacy
    text-only evidence, mixed failures and multi-step progress keep their ordinary charge; partial authorized edits
    are exempt, kept and resumed (operator decision), while changes outside the task's paths and an unverifiable
    checkout keep the charge; restart, pause, stop, cancellation and reset-retries; unique launch identities;
  * crash consistency: deterministic fault injection at every new persistence boundary (`SimulatedCrash`);
  * reporting: worker status / health / waiting / attention; Automatic PR Repair's own launch cap; the AI review and
    the planner keep their own budgets.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from feature_coordinator.autonomy import (
    CANCELLED, CRITICAL, SUBSCRIPTION, TRANSIENT, Outcome, Scheduling, apply_outcome, limit_outcome, load_scheduling,
    write_control,
)
from feature_coordinator.service_commands import health_report
from feature_coordinator.checkpoints import classify_uncommitted, record_intent, step_by_key
from feature_coordinator.cli import EXAMPLE_CONFIG
from feature_coordinator.cli import main as cli_main
from feature_coordinator.config import WorkerConfig, config_from_mapping, default_config
from feature_coordinator.errors import ConfigError, CoordinatorError, StateDirError
from feature_coordinator.issue_sync import SimulatedCrash
from feature_coordinator.model import TaskState, transition_task
from feature_coordinator.planning_subscription import plan_wait as planning_wait
from feature_coordinator.review_subscription import plan_wait as review_wait
from feature_coordinator.runners import RunRequest, RunResult
from feature_coordinator.service import begin_launch, finish_retry, with_progress
from feature_coordinator.store import StateStore, atomic_write_json
from feature_coordinator.subscription_limit import SubscriptionLimit, iso
from feature_coordinator.task_budget import (
    PROGRESS, WORKSPACE, budget_line, budget_view, exemption_problem, ordinary_used, subscription_window,
)
from feature_coordinator.workflow import TaskSpec

from test_fc_autonomy import STEPS, T0, Rig, fail, long_waits, state_is, task_with
from test_fc_publish import PubRig, github_origin, remote  # pylint: disable=unused-import
from test_fc_repair import agent, follows, last, no_reviewer_process, repair_config, requested  # pylint: disable=unused-import
from test_fc_repair import attention as repair_attention
from test_fc_task_subscription import NOTICE, RESET, RETRY, TASK, cli_rig, limit_dict, limited, times

HOUR, DAY, RECHECK = 3600, 86400, 900
LEGACY_FIELDS = frozenset({"schema_version", "task_id", "feature_id", "launches", "attempts", "next_attempt_at",
                           "waiting", "attention", "in_flight", "history", "revision"})  # the pre-#102 strict reader


def worker(**overrides: Any) -> WorkerConfig:
    return dataclasses.replace(default_config().worker, **overrides)


def structured(reset: float | None = None) -> Outcome:
    return limit_outcome(SubscriptionLimit.from_dict(limit_dict(reset)))


def flying(launch: int, *, repair: bool = False, baseline: bool = True) -> Scheduling:
    """A record with *launch* in flight (written ahead), as begin_launch leaves it."""
    flight: dict[str, Any] = {"launch": launch, "instance": "i", "started_at": "2026-01-01T00:00:00Z", "tag": "i.1"}
    if baseline:
        flight["baseline"] = {"head": "h", "checkpoints": "c", "outside": "o", "repair": repair}
    return Scheduling(id="f.a", feature_id="f", launches=launch, in_flight=flight)


def without_progress(outcome: Outcome, *progress: str, workspace: tuple[str, ...] = ()) -> Outcome:
    """*outcome* as with_progress leaves it: its workspace verified (else *workspace*), *progress* made ([]: none)."""
    return dataclasses.replace(outcome, evidence={**outcome.evidence, WORKSPACE: list(workspace),
                                                  PROGRESS: list(progress)})


def verified_only(outcome: Outcome) -> Outcome:
    return dataclasses.replace(outcome, evidence={**outcome.evidence, WORKSPACE: []})


def writes(repo: Path, path: str, result: RunResult):
    """A run that changes one of the task's own files, then ends with *result* (progress before the limit)."""
    def run(_request: RunRequest) -> RunResult:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("PARTIAL = True\n", encoding="utf-8")
        return result
    return run


def window(rig: Rig) -> dict[str, Any]:
    return rig.sched(TASK).subscription or {}


def started_launches(rig: Rig) -> list[int]:
    return [e["launch"] for e in rig.events("worker-agent-started")]


# -- 1. the policy -----------------------------------------------------------------------------------------------------

def test_a_trusted_limit_without_progress_is_exempted_once() -> None:
    rec, task = flying(1), task_with(TaskState.FAILED, "x")
    apply_outcome(rec, task, without_progress(structured()), worker(), T0, 1)
    assert rec.exempt == [1] and ordinary_used(rec) == 0 and rec.history[-1]["charge"] == "exempt"
    assert exemption_problem(rec, without_progress(structured()), 1) == "already exempted or before the last reset"
    rec.in_flight = None  # settled: a second settlement of the same launch is never exempted again
    assert exemption_problem(rec, without_progress(structured()), 1) == "not the launch in flight"


@pytest.mark.parametrize("rec,outcome,launch,why", [
    (flying(1), without_progress(Outcome(SUBSCRIPTION, "usage limit reached", retry_at=RESET)), 1,
     "not a subscription limit reported by Claude Code's own envelope"),  # legacy text-only evidence
    (flying(1), without_progress(Outcome(TRANSIENT, "read ECONNRESET")), 1, "not a subscription limit"),
    (flying(1), without_progress(structured()), None, "no launch"),
    (flying(2), without_progress(structured()), 1, "not the launch in flight"),
    (flying(1, baseline=False), without_progress(structured()), 1, "no baseline was recorded"),
    (flying(1, repair=True), without_progress(structured()), 1, "a repair agent's launch (github.repair budget)"),
    (flying(1), structured(), 1, "its workspace could not be verified"),
    (flying(1), without_progress(structured(), workspace=("uncommitted files outside its authorized paths changed",)),
     1, "its workspace is not verified: uncommitted files outside its authorized paths changed"),
    (flying(1), verified_only(structured()), 1, "its progress could not be determined"),
    (flying(1), without_progress(structured(), "a checkpoint was recorded or settled (a step completed)"), 1,
     "it made progress: a checkpoint was recorded or settled (a step completed)"),
    (dataclasses.replace(flying(1), charge_base=1), without_progress(structured()), 1, "before the last reset"),
], ids=["legacy-text", "transient", "no-launch", "other-launch", "no-baseline", "repair", "workspace-unknown",
        "outside-changed", "progress-unknown", "progress", "before-reset"])
def test_only_a_trusted_limit_of_the_launch_in_flight_without_progress_is_exempted(rec: Scheduling, outcome: Outcome,
                                                                                  launch: Any, why: str) -> None:
    assert why in exemption_problem(rec, outcome, launch)
    apply_outcome(rec, task_with(TaskState.FAILED, "x"), outcome, worker(), T0, launch)
    assert not rec.exempt and ordinary_used(rec) == rec.launches - rec.charge_base


def fallback(config: WorkerConfig, reset_after: float | None = None) -> tuple[list[float], str]:
    """Settle one trusted limit after another at each scheduled retry, until the policy stops: (notice times, why)."""
    rec, now, notices = Scheduling(id="f.a", feature_id="f"), T0, []
    while len(notices) < 500:  # bounded: a policy that never stops fails here instead of hanging
        rec.launches += 1
        rec.in_flight = {"launch": rec.launches, "baseline": {"repair": False}}
        notices.append(now)
        reset = now + reset_after if reset_after is not None else None
        apply_outcome(rec, task_with(TaskState.FAILED, "x"), without_progress(structured(reset)), config, now,
                      rec.launches)
        rec.in_flight = None
        if rec.attention:
            assert ordinary_used(rec) == 0 and rec.exempt == list(range(1, rec.launches + 1))
            return notices, rec.attention["reason"]
        assert rec.next_attempt_at is not None
        now = rec.next_attempt_at
    raise AssertionError("the recovery window never stopped")


def test_all_36_rechecks_and_the_exact_nine_hour_fallback_boundary() -> None:
    notices, why = fallback(worker())
    assert notices == [T0 + RECHECK * n for n in range(37)]  # the first notice and 36 rechecks
    assert notices[-1] - notices[0] == 9 * HOUR and "beyond 36 rechecks" in why


def test_a_reliable_reset_is_retried_sixty_seconds_after_it() -> None:
    rec = flying(1)
    apply_outcome(rec, task_with(TaskState.FAILED, "x"), without_progress(structured(RESET)), worker(), T0, 1)
    assert rec.next_attempt_at == RESET + 60 and rec.subscription["reliable"] is True
    assert rec.subscription["reset_source"] == "cli-epoch" and rec.waiting["reason"].endswith("reported by the CLI)")


def test_the_seven_day_window_from_the_first_notice_bounds_reported_resets() -> None:
    notices, why = fallback(worker(), reset_after=2 * DAY)  # every reset reported two days ahead
    assert notices == [T0, T0 + 2 * DAY + 60, T0 + 4 * DAY + 120, T0 + 6 * DAY + 180]
    assert "beyond the subscription recovery deadline" in why and iso(T0 + 7 * DAY) in why


def test_the_window_admits_a_retry_exactly_at_its_deadline() -> None:
    notices, why = fallback(worker(subscription_max_rechecks=200, subscription_max_wait_seconds=HOUR))
    assert notices == [T0, T0 + 900, T0 + 1800, T0 + 2700, T0 + 3600]  # T0 + 3600 is the deadline itself
    assert "beyond the subscription recovery deadline" in why


def test_a_reset_beyond_the_window_is_not_trusted_and_the_interval_is_used() -> None:
    rec = flying(1)
    apply_outcome(rec, task_with(TaskState.FAILED, "x"), without_progress(structured(T0 + 8 * DAY)), worker(), T0, 1)
    assert rec.next_attempt_at == T0 + RECHECK and rec.subscription["reliable"] is False


def test_a_configuration_change_only_ever_shortens_a_running_window() -> None:
    rec = flying(1)
    subscription_window(rec, without_progress(structured()), worker(), T0, 1, 0)
    assert (rec.subscription["deadline_epoch"], rec.subscription["max_rechecks"]) == (T0 + 7 * DAY, 36)
    longer = worker(subscription_max_rechecks=200, subscription_max_wait_seconds=8 * DAY)
    subscription_window(rec, without_progress(structured()), longer, T0 + 900, 2, 1)
    assert (rec.subscription["deadline_epoch"], rec.subscription["max_rechecks"]) == (T0 + 7 * DAY, 36)
    shorter = worker(subscription_max_rechecks=3, subscription_max_wait_seconds=HOUR)
    *_rest, problem = subscription_window(rec, without_progress(structured()), shorter, T0 + 1800, 3, 2)
    assert (rec.subscription["deadline_epoch"], rec.subscription["max_rechecks"]) == (T0 + HOUR, 3) and not problem
    *_rest, problem = subscription_window(rec, without_progress(structured()), longer, T0 + 2700, 4, 3)
    assert "beyond 3 rechecks" in problem  # restoring the configuration does not widen it again


# -- 2. the service: recovery, the ordinary budget, progress -----------------------------------------------------------

def test_a_fallback_recovery_after_five_and_a_half_hours_keeps_the_ordinary_budget(repo: Path, state_dir: Path) -> None:
    """No reliable reset: 22 rechecks that changed nothing, then the subscription is back 5.5 h after the first notice;
    the ordinary budget (10) was never touched by them."""
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None)] * 22})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=200).run()
    assert rig.config.worker.max_launches_per_task == 10 and rig.task(TASK).state is TaskState.VERIFIED
    assert times(rig) == [T0 + RECHECK * n for n in range(23)] and times(rig)[-1] == T0 + 5.5 * HOUR
    rec = rig.sched(TASK)
    assert (rec.launches, rec.exempt, ordinary_used(rec)) == (23, list(range(1, 23)), 1)
    sub = rec.subscription
    assert (sub["notices"], sub["pending"], sub["exhausted"]) == (22, False, None)
    assert started_launches(rig) == list(range(1, 24))


def test_the_exact_nine_hour_boundary_still_recovers(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None)] * 36})  # the 36th recheck finds it available
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=250).run()
    assert rig.task(TASK).state is TaskState.VERIFIED and times(rig)[-1] == T0 + 9 * HOUR
    assert (rig.sched(TASK).launches, ordinary_used(rig.sched(TASK))) == (37, 1)


def test_an_exhausted_window_stays_exhausted_after_a_restart(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None)] * 40})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=250).run()
    rig.clock.now += 30 * DAY
    rig.service(max_cycles=5).run()  # a restarted service, much later
    rec = rig.sched(TASK)
    assert len(rig.log) == 37 and rec.attention["category"] == SUBSCRIPTION and rec.subscription["pending"] is False
    assert rig.task(TASK).state is TaskState.FAILED


def test_the_ordinary_budget_is_still_enforced(repo: Path, state_dir: Path) -> None:
    """Exempt limits do not count (an uncommitted edit within the task's paths included); every other launch does."""
    rig = cli_rig(repo, state_dir, config=long_waits(max_launches_per_task=2), plan={TASK: [
        writes(repo, "backend/src/partial.py", limited(None)),  # a partial authorized edit, then the limit: exempt
        fail("read ECONNRESET"),                                 # transient: ordinary 1
        limited(None),                                           # a recheck that changed nothing: exempt
        fail("read ECONNRESET")]})                               # transient: ordinary 2
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=60).run()
    rec = rig.sched(TASK)
    assert len(rig.log) == 4 and (rec.launches, rec.exempt, ordinary_used(rec)) == (4, [1, 3], 2)
    assert rec.attention["category"] == CRITICAL and "launch budget exhausted (2 of 2)" in rec.attention["reason"]
    assert [h.get("charge") for h in rec.history[:4]] == ["exempt", None, "exempt", None]


def test_legacy_text_only_evidence_grants_no_exemption(repo: Path, state_dir: Path) -> None:
    """Codex and the in-process runners: their limits are still waited for (and counted in the window), but every
    such launch keeps its ordinary charge — the ordinary budget ends it."""
    rig = Rig(repo, state_dir, config=long_waits(max_launches_per_task=3),
              plan={"backend": {TASK: [fail("You've hit your usage limit")] * 10}})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=60).run()
    rec = rig.sched(TASK)
    assert len(rig.log) == 3 and not rec.exempt and ordinary_used(rec) == 3
    assert [h["category"] for h in rec.history] == [SUBSCRIPTION] * 3 + [CRITICAL]
    assert {h.get("charge") for h in rec.history[:3]} == {
        "ordinary: not a subscription limit reported by Claude Code's own envelope"}
    assert rec.subscription["notices"] == 3 and rec.subscription["structured"] is False


def test_mixed_ordinary_and_subscription_failures_share_one_window(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None), fail("read ECONNRESET"), limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=60).run()
    rec = rig.sched(TASK)
    assert rig.task(TASK).state is TaskState.VERIFIED and [h["category"] for h in rec.history] == [
        SUBSCRIPTION, TRANSIENT, SUBSCRIPTION, "success"]
    assert (rec.launches, rec.exempt, ordinary_used(rec)) == (4, [1, 3], 2)
    assert rec.attempts == {SUBSCRIPTION: 2, TRANSIENT: 1} and rec.subscription["notices"] == 2  # the same window
    assert rec.subscription["since_epoch"] == T0 and rec.subscription["pending"] is False


def test_a_multi_step_launch_that_completed_a_step_keeps_its_charge(repo: Path, state_dir: Path) -> None:
    """Launch 1 completes `models`, then hits the limit at `service`: progress (a checkpoint, a commit) — ordinary.
    Launch 2 hits it again at once: exempt. Launch 3 finishes. Completed steps never run again."""
    rig = cli_rig(repo, state_dir, plan={"w4.api#service": [limited(None), limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API", steps=STEPS))
    rig.service(until=state_is("AVAILABLE"), max_cycles=60).run()
    assert [k for k, _t in rig.log] == ["w4.api#models", "w4.api#service", "w4.api#service", "w4.api#service",
                                       "w4.api#endpoints"]
    rec = rig.sched(TASK)
    assert (rec.launches, rec.exempt, ordinary_used(rec)) == (3, [2], 2)
    assert rec.history[0]["charge"].startswith("ordinary: it made progress: the feature branch moved")
    assert "a checkpoint was recorded or settled" in rec.history[0]["charge"] and rec.history[1]["charge"] == "exempt"


# -- 2a. partial authorized work: uncommitted edits within the task's paths are not progress (operator decision) -------

PARTIAL = "backend/src/partial.py"


def partial(repo: Path, result: RunResult, line: str = "PARTIAL = 1\n"):
    """A launch that leaves an uncommitted edit within the task's authorized paths, then ends with *result*."""
    def run(_request: RunRequest) -> RunResult:
        (repo / PARTIAL).parent.mkdir(parents=True, exist_ok=True)
        with (repo / PARTIAL).open("a", encoding="utf-8") as handle:
            handle.write(line)
        return result
    return run


def resumes(repo: Path, seen: list[str]):
    """The launch after the reset: it finds the earlier partial edit in place and completes it."""
    def run(request: RunRequest) -> RunResult:
        seen.append((repo / PARTIAL).read_text(encoding="utf-8"))
        request.workspace.write_text(PARTIAL, seen[-1] + "DONE = True\n")
        return RunResult("claude", "completed", changed_paths=list(request.workspace.changed))
    return run


def committed(repo: Path, path: str) -> str:
    return subprocess.run(["git", "show", f"feature/w4:{path}"], cwd=repo, capture_output=True, text=True,
                          check=True).stdout


def test_partial_authorized_edits_before_a_limit_are_exempted_and_resumed_after_the_reset(repo: Path,
                                                                                         state_dir: Path) -> None:
    """Production `max_launches_per_task: 1`: the agent edits its own files, then hits a genuine limit. The launch is
    exempt, the edits stay in place (uncommitted, never discarded) while the task waits, and the same task resumes
    from them after the reset and completes — its one ordinary launch is the successful one."""
    seen: list[str] = []
    rig = cli_rig(repo, state_dir, config=long_waits(max_launches_per_task=1),
                  plan={TASK: [partial(repo, limited()), resumes(repo, seen)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert (rec.launches, rec.exempt, ordinary_used(rec), rec.next_attempt_at) == (1, [1], 0, RETRY)
    assert rec.history[-1]["charge"] == "exempt" and rec.attention is None
    assert (repo / PARTIAL).read_text(encoding="utf-8") == "PARTIAL = 1\n"
    assert classify_uncommitted(rig.coord, rig.task(TASK)) == {"own": [PARTIAL], "other_roles": [], "unowned": []}
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert rig.task(TASK).state is TaskState.VERIFIED and seen == ["PARTIAL = 1\n"] and times(rig) == [T0, RETRY]
    assert (rec.launches, rec.exempt, ordinary_used(rec)) == (2, [1], 1) and started_launches(rig) == [1, 2]
    assert committed(repo, PARTIAL) == "PARTIAL = 1\nDONE = True\n"


@pytest.mark.parametrize("config,launches,until,why", [
    (long_waits(max_launches_per_task=1), 37, T0 + 9 * HOUR, "beyond 36 rechecks"),
    (long_waits(max_launches_per_task=1, subscription_max_wait_seconds=HOUR), 5, T0 + HOUR,
     "beyond the subscription recovery deadline"),
], ids=["36-rechecks", "deadline"])
def test_repeated_limits_with_partial_edits_stay_within_the_subscription_budget(repo: Path, state_dir: Path,
                                                                               config: Any, launches: int,
                                                                               until: float, why: str) -> None:
    """Every launch adds a partial authorized edit before the limit: each is exempt, so the ordinary budget (1) never
    ends it — the independent recheck budget or the window's deadline does, and every edit is kept."""
    plan = [partial(repo, limited(None), f"STEP_{n} = 1\n") for n in range(60)]
    rig = cli_rig(repo, state_dir, config=config, plan={TASK: plan})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=300).run()
    rec = rig.sched(TASK)
    assert len(rig.log) == launches and times(rig)[-1] == until
    assert started_launches(rig) == list(range(1, launches + 1))
    assert (rec.launches, rec.exempt, ordinary_used(rec)) == (launches, list(range(1, launches + 1)), 0)
    assert rec.attention["category"] == SUBSCRIPTION and why in rec.attention["reason"]
    assert (repo / PARTIAL).read_text(encoding="utf-8").splitlines() == [f"STEP_{n} = 1" for n in range(launches)]
    rig.clock.now += DAY
    rig.service(max_cycles=3).run()  # bounded: nothing more starts without an operator
    assert len(rig.log) == launches


def test_a_completed_step_without_a_commit_keeps_the_ordinary_charge(repo: Path, state_dir: Path) -> None:
    """Launch 1 completes `models` with no changes (a `no-changes` checkpoint, the branch unchanged), then edits its
    own files and hits the limit at `service`: a checkpoint was recorded — ordinary, despite no commit."""
    rig = cli_rig(repo, state_dir, plan={"w4.api#models": [RunResult("claude", "completed")],
                                         "w4.api#service": [partial(repo, limited(None))]})
    rig.activate(TaskSpec("api", "backend", "API", steps=STEPS))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert [k for k, _t in rig.log] == ["w4.api#models", "w4.api#service"] and not rec.exempt
    assert rec.history[0]["charge"] == "ordinary: it made progress: a checkpoint was recorded or settled (a step " \
                                       "completed)"
    assert ordinary_used(rec) == 1 and (repo / PARTIAL).exists()


def test_only_commits_and_checkpoints_are_progress(repo: Path, state_dir: Path) -> None:
    """launch_changes directly: an uncommitted authorized edit is nothing; a commit on the feature branch and a
    recorded checkpoint each are progress, apart."""
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API", steps=STEPS))
    head = rig.coord.git.rev_parse("refs/heads/feature/w4")
    begin_launch(rig.coord, rig.task(TASK), head, instance="i", worker_id="w", per_attempt=2)
    (repo / PARTIAL).write_text("PARTIAL = 1\n", encoding="utf-8")
    evidence = with_progress(rig.coord, TASK, structured(), 1).evidence
    assert (evidence[WORKSPACE], evidence[PROGRESS]) == ([], [])
    task = rig.task(TASK)
    record_intent(rig.coord.store, task, step=step_by_key(task, "models"), attempt="a", agent="claude", model="m",
                  base=head, files={}, summary="", verification={}, local={})
    assert with_progress(rig.coord, TASK, structured(), 1).evidence[PROGRESS] == [
        "a checkpoint was recorded or settled (a step completed)"]
    begin_launch(rig.coord, rig.task(TASK), head, instance="i", worker_id="w", per_attempt=2)  # its baseline: that
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-qm",
                    "x"], cwd=repo, check=True)  # checkpoint; then a commit alone
    progress = with_progress(rig.coord, TASK, structured(), 2).evidence[PROGRESS]
    assert len(progress) == 1 and progress[0].startswith(f"the feature branch moved ({head[:12]} → ")


def outside_edit(repo: Path, path: str, result: RunResult | None = None):
    """A launch that edits its own files AND a file outside the task's paths, then ends with *result* (a genuine
    limit by default)."""
    def run(request: RunRequest) -> RunResult:
        partial(repo, limited())(request)
        (repo / path).write_text("changed by the launch\n", encoding="utf-8")
        return result or limited()
    return run


def needs_integrity_attention(rig: Rig, owners: str) -> None:
    """An unexplained outside change: CRITICAL attention, the ordinary charge kept, no automatic retry — not even much
    later — and the task's own partial edit left in place."""
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [CRITICAL] and rec.next_attempt_at is None
    assert (rec.launches, rec.exempt, ordinary_used(rec)) == (1, [], 1) and rec.attention["category"] == CRITICAL
    assert rec.attention["reason"].startswith(f"unexplained changes outside backend's paths: uncommitted files of "
                                              f"{owners} changed during the launch")
    rig.clock.now += 8 * DAY
    rig.service(max_cycles=3).run()
    assert len(rig.log) == 1 and rig.sched(TASK).attention["category"] == CRITICAL
    assert (rig.coord.root / PARTIAL).exists()


@pytest.mark.parametrize("path,owners", [("frontend/src/view.ts", "frontend's paths"), ("NOTES.md", "unowned paths")],
                         ids=["other-role", "unowned"])
def test_an_edit_of_an_already_uncommitted_file_outside_the_paths_requires_attention(repo: Path, state_dir: Path,
                                                                                    path: str, owners: str) -> None:
    """The file was already uncommitted before the launch, so the integrity check's new-path comparison cannot see the
    launch's edit of it; compared by content against the baseline, it is an integrity failure, not a recoverable
    limit."""
    rig = cli_rig(repo, state_dir, plan={TASK: [outside_edit(repo, path)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    (repo / path).write_text("before the launch\n", encoding="utf-8")
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    needs_integrity_attention(rig, owners)


def test_a_legacy_limit_with_an_outside_edit_requires_attention_too(repo: Path, state_dir: Path) -> None:
    """Text-only evidence (Codex, the in-process runners) is waited for too: an outside edit stops that as well."""
    rig = Rig(repo, state_dir, config=long_waits(), plan={"backend": {TASK: [
        outside_edit(repo, "NOTES.md", fail("You've hit your usage limit"))]}})
    rig.activate(TaskSpec("api", "backend", "API"))
    (repo / "NOTES.md").write_text("before the launch\n", encoding="utf-8")
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    needs_integrity_attention(rig, "unowned paths")


def test_untouched_outside_files_and_partial_authorized_edits_keep_the_exemption(repo: Path, state_dir: Path) -> None:
    """Files of another role and an unowned file, uncommitted before the launch and left as they were; the launch
    edits only its own files: exempt, waiting for the reset — never an integrity failure."""
    rig = cli_rig(repo, state_dir, plan={TASK: [partial(repo, limited())]})
    rig.activate(TaskSpec("api", "backend", "API"))
    for path in ("frontend/src/view.ts", "NOTES.md"):
        (repo / path).write_text("before the launch\n", encoding="utf-8")
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert (rec.exempt, ordinary_used(rec), rec.next_attempt_at, rec.attention) == ([1], 0, RETRY, None)
    assert rec.history[0]["charge"] == "exempt" and (repo / PARTIAL).read_text(encoding="utf-8") == "PARTIAL = 1\n"


def test_a_new_file_outside_the_paths_is_an_integrity_failure_and_never_exempted(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [outside_edit(repo, "frontend/src/hijack.ts")]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [CRITICAL] and not rec.exempt and ordinary_used(rec) == 1
    assert "unexplained changes outside backend's paths" in rec.attention["reason"] and (repo / PARTIAL).exists()


@pytest.mark.parametrize("retarget", [False, True], ids=["unchanged", "retargeted"])
def test_an_outside_link_is_compared_by_its_target_and_never_followed(repo: Path, state_dir: Path, tmp_path: Path,
                                                                      retarget: bool) -> None:
    """An unowned, uncommitted link pointing out of the checkout (to a directory: never read): unchanged, it allows the
    exemption; retargeted by the launch (the same path, so the new-path comparison cannot see it), it is an integrity
    failure."""
    for name in ("elsewhere", "other"):
        (tmp_path / name).mkdir()
    (repo / "LINK").symlink_to(tmp_path / "elsewhere")

    def run(request: RunRequest) -> RunResult:
        if retarget:
            (repo / "LINK").unlink()
            (repo / "LINK").symlink_to(tmp_path / "other")
        return partial(repo, limited())(request)
    rig = cli_rig(repo, state_dir, plan={TASK: [run]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION" if retarget else "WAITING"), max_cycles=10).run()
    if retarget:
        needs_integrity_attention(rig, "unowned paths")
    else:
        assert rig.sched(TASK).history[0]["charge"] == "exempt" and rig.sched(TASK).exempt == [1]


def test_a_concurrent_roles_changes_stay_attributed_to_it(repo: Path, state_dir: Path) -> None:
    """W2 attribution (workflow._concurrent_roles, the same rule): a role that claimed during the launch, or already
    held a claim at its start, owns the changes in its paths — not an integrity failure, though the exemption is
    refused (no isolation tells which agent wrote them). An earlier, finished run of that role explains nothing, and no
    role ever explains an unowned path."""
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    store, head = rig.coord.store, rig.coord.git.rev_parse("refs/heads/feature/w4")
    for path in ("frontend/src/view.ts", "NOTES.md"):
        (repo / path).write_text("before the launch\n", encoding="utf-8")
    with store.transaction():  # an earlier, finished run of the role: before the launches' marks
        store.append_event("claim", task="w4.ui", role="frontend", pid=1)

    def launch(change: str, concurrent: str = "") -> Outcome:
        begun = begin_launch(rig.coord, rig.task(TASK), head, instance="i", worker_id="w", per_attempt=2)
        with store.transaction():
            if concurrent == "held":  # released again before the settlement
                store.delete_claim("w4.ui")
            if concurrent == "claimed":  # claimed while the launch ran
                store.append_event("claim", task="w4.ui", role="frontend", pid=2)
        (repo / change).write_text(f"changed by launch {begun[0]}\n", encoding="utf-8")
        return with_progress(rig.coord, TASK, structured(), begun[0])
    attributed = "files of a concurrently running role changed: frontend's paths"
    assert launch("frontend/src/view.ts", "claimed").evidence[WORKSPACE] == [attributed]
    with store.transaction():
        store.save_claim("w4.ui", {"task_id": "w4.ui", "role": "frontend"})  # held at the next launch's start
    outcome = launch("frontend/src/view.ts", "held")
    assert outcome.category == SUBSCRIPTION and outcome.evidence[WORKSPACE] == [attributed]
    assert exemption_problem(rig.sched(TASK), outcome, 2) == f"its workspace is not verified: {attributed}"
    unowned = launch("NOTES.md", "claimed")
    assert unowned.category == CRITICAL and "uncommitted files of unowned paths changed" in unowned.reason
    earlier = launch("frontend/src/view.ts")  # only the earlier, finished run: nobody explains it
    assert earlier.category == CRITICAL and "uncommitted files of frontend's paths changed" in earlier.reason


def test_an_incomplete_workspace_baseline_fails_closed_without_an_integrity_verdict(repo: Path,
                                                                                   state_dir: Path) -> None:
    """A baseline without what attribution needs (an in-flight record of an earlier build): nothing can be judged
    an integrity failure, and nothing is exempted."""
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    store = rig.coord.store
    (repo / "NOTES.md").write_text("before the launch\n", encoding="utf-8")
    begin_launch(rig.coord, rig.task(TASK), rig.coord.git.rev_parse("refs/heads/feature/w4"), instance="i",
                 worker_id="w", per_attempt=2)
    with store.transaction():
        rec = rig.sched(TASK)
        del rec.in_flight["baseline"]["mark"]
        store.save_record("scheduling", rec)
    (repo / "NOTES.md").write_text("changed by the launch\n", encoding="utf-8")
    outcome = with_progress(rig.coord, TASK, structured(), 1)
    assert outcome.category == SUBSCRIPTION and outcome.evidence[WORKSPACE] == ["its workspace baseline is incomplete"]


def test_the_worker_service_admits_no_concurrent_role_during_a_launch(repo: Path, state_dir: Path) -> None:
    """Where concurrent roles are supported at all: not beside the Worker service, which holds the agent-exclusive
    flag (sequential mode) — another role's claim is refused while a launch runs, so no concurrent role can explain a
    change outside the task's paths there."""
    refused: list[str] = []

    def run(request: RunRequest) -> RunResult:
        try:
            rig.coord.claims.claim("w4.ui", role="frontend", branch="feature/w4",
                                   head_sha=rig.coord.git.rev_parse("refs/heads/feature/w4"))
        except CoordinatorError as exc:
            refused.append(str(exc))
        return partial(repo, limited())(request)
    rig = cli_rig(repo, state_dir, plan={TASK: [run]})
    rig.activate(TaskSpec("api", "backend", "API"), TaskSpec("ui", "frontend", "UI"))
    rig.service(max_cycles=1).run()
    assert len(refused) == 1 and "sequential mode" in refused[0] and rig.sched(TASK).exempt == [1]


def test_an_unreadable_file_outside_the_paths_prevents_the_exemption(repo: Path, state_dir: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    from feature_coordinator import service as service_module  # pylint: disable=import-outside-toplevel
    (repo / "NOTES.md").write_text("before the launch\n", encoding="utf-8")
    real, reads = service_module._content, []

    def unreadable(target: Path) -> Any:  # read at the baseline; unreadable at the settlement
        if target.name == "NOTES.md":
            reads.append(target)
            if len(reads) > 1:
                raise PermissionError(13, "Permission denied", str(target))
        return real(target)
    monkeypatch.setattr(service_module, "_content", unreadable)
    rig = cli_rig(repo, state_dir, plan={TASK: [partial(repo, limited())]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert not rec.exempt and ordinary_used(rec) == 1 and rec.history[0]["charge"] == (
        "ordinary: its workspace is not verified: files outside its authorized paths could not be read: ['NOTES.md']")


# -- 3. restart, pause, stop, cancellation, reset-retries ----------------------------------------------------------

def short_window(**overrides: Any):
    return long_waits(subscription_max_wait_seconds=HOUR, **overrides)


def test_a_restart_after_the_deadline_never_retries(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, config=short_window(), plan={TASK: [limited(None)] * 5})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    assert rig.sched(TASK).next_attempt_at == T0 + RECHECK
    rig.clock.now = T0 + HOUR + 1  # the service was down past the window's deadline; the retry was due long ago
    report = health_report(rig.coord.store, rig.config, rig.clock.now)
    assert report["tasks"][0]["status"] == "needs-attention" and not report["healthy"]
    assert report["tasks"][0]["budget"]["subscription"]["expired"] is True
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert len(rig.log) == 1 and rec.launches == 1 and rec.attention["category"] == SUBSCRIPTION
    assert "recovery window ended" in rec.attention["reason"] and rec.subscription["pending"] is False


def test_a_resume_after_the_deadline_never_retries(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, config=short_window(), plan={TASK: [limited(None)] * 5})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    since, deadline = window(rig)["since_epoch"], window(rig)["deadline_epoch"]
    write_control(rig.coord.store, pause=True)
    rig.clock.now = T0 + 600
    rig.service(max_cycles=3).run()
    assert (window(rig)["since_epoch"], window(rig)["deadline_epoch"]) == (since, deadline)  # pause changes nothing
    rig.clock.now = T0 + 2 * HOUR
    write_control(rig.coord.store, pause=False)
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    assert len(rig.log) == 1 and "recovery window ended" in rig.sched(TASK).attention["reason"]


def test_a_cancelled_retry_keeps_its_charge_and_the_window(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None), RunResult("claude", "cancelled", error="stopped"),
                                                limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=60).run()
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [SUBSCRIPTION, CANCELLED, SUBSCRIPTION, "success"]
    assert (rec.exempt, ordinary_used(rec), rec.subscription["notices"]) == ([1, 3], 2, 2)
    assert times(rig)[1] == T0 + RECHECK and times(rig)[3] == times(rig)[2] + RECHECK


def test_a_stop_while_waiting_and_a_restart_keep_the_window(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None), limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    before = window(rig)
    rig.clock.now = T0 + 60

    def stop_once(service: Any) -> bool:
        if service.cycles == 1:
            write_control(rig.coord.store, stop="graceful")
        return False
    rig.service(until=stop_once, max_cycles=5).run()
    assert window(rig) == before and len(rig.log) == 1
    rig.service(until=state_is("AVAILABLE"), max_cycles=30).run()
    rec = rig.sched(TASK)
    assert (rec.subscription["since_epoch"], rec.subscription["notices"], rec.exempt) == (T0, 2, [1, 2])


def test_reset_retries_starts_new_budgets_and_keeps_the_launch_identity(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, config=long_waits(subscription_max_rechecks=1), plan={TASK: [limited(None)] * 3})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=30).run()
    assert rig.sched(TASK).attention["category"] == SUBSCRIPTION and rig.sched(TASK).launches == 2
    base = ["--repo", str(rig.coord.root), "--state-dir", str(rig.coord.store.root)]
    assert cli_main([*base, "worker", "reset-retries", TASK, "--apply"]) == 0
    rec = rig.sched(TASK)
    assert (rec.launches, rec.charge_base, rec.exempt, rec.subscription, rec.attempts) == (2, 2, [], None, {})
    assert rig.task(TASK).state is TaskState.READY
    rig.clock.now += DAY
    rig.service(until=state_is("AVAILABLE"), max_cycles=30).run()  # launch 3: a new window; launch 4 succeeds
    rec = rig.sched(TASK)
    assert started_launches(rig) == [1, 2, 3, 4] and (rec.exempt, ordinary_used(rec)) == ([3], 1)
    assert rec.subscription["since_epoch"] == times(rig)[2] > T0 + DAY and rec.subscription["notices"] == 1
    reset = rig.events("worker-retries-reset")
    assert reset[0]["launches"] == 2 and reset[0]["exempt_before"] == 2


def test_launch_identities_are_unique_across_exemptions_resets_and_crashes(repo: Path, state_dir: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None), limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()  # launch 1: exempt
    spawn = rig.spawn

    def crash(*_args: Any, **_kwargs: Any) -> Any:  # the service dies right after the write-ahead and the marker
        monkeypatch.setattr(rig, "spawn", spawn)
        raise SimulatedCrash("before-spawn")
    monkeypatch.setattr(rig, "spawn", crash)
    rig.clock.now = T0 + RECHECK
    with pytest.raises(SimulatedCrash):
        rig.service(max_cycles=5).run()
    assert rig.sched(TASK).in_flight["launch"] == 2
    assert cli_main(["--state-dir", str(rig.coord.store.root), "worker", "reset-retries", TASK, "--apply"]) == 0
    rig.service(until=state_is("AVAILABLE"), max_cycles=30).run()  # launch 2 settled (interrupted); 3, 4 run
    rec = rig.sched(TASK)
    assert started_launches(rig) == [1, 2, 3, 4]
    assert [h["launch"] for h in rec.history if h["launch"] is not None] == [1, 2, 3, 4]
    assert [h["category"] for h in rec.history if h["launch"] == 2] == ["interrupted"]
    assert rec.launches == 4 and rec.exempt == [3] and len(set(started_launches(rig))) == 4


# -- 4. crash consistency (deterministic fault injection) ------------------------------------------------------------

def crash_once(monkeypatch: pytest.MonkeyPatch, cls: Any, name: str, when) -> list[str]:
    """Make cls.name raise SimulatedCrash the first time *when(args, kwargs)* holds (before it acts)."""
    original, fired = getattr(cls, name), []

    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not fired and when(args, kwargs):
            fired.append(name)
            raise SimulatedCrash(name)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(cls, name, wrapped)
    return fired


def test_a_crash_before_the_settlement_write_settles_it_once_after_the_restart(repo: Path, state_dir: Path,
                                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    fired = crash_once(monkeypatch, StateStore, "save_record", lambda a, _k: a[0] == "scheduling"
                       and getattr(a[1], "in_flight", 1) is None and getattr(a[1], "subscription", None))
    with pytest.raises(SimulatedCrash):
        rig.service(max_cycles=10).run()
    rec = rig.sched(TASK)
    assert fired and rec.in_flight["launch"] == 1 and not rec.exempt and rec.subscription is None
    rig.service(max_cycles=1).run()  # the restart settles launch 1 from its evidence, then waits
    rec = rig.sched(TASK)
    assert (rec.in_flight, rec.exempt, rec.subscription["notices"], rec.next_attempt_at) == (None, [1], 1, RETRY)
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    assert times(rig) == [T0, RETRY] and rig.sched(TASK).exempt == [1] and rig.sched(TASK).launches == 2


def test_restarts_keep_partial_authorized_work_and_the_budget_without_duplicates(
        repo: Path, state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A limited launch with partial authorized edits; the Worker crashes right before its settlement write and is
    restarted twice before the retry is due: the launch is settled once (exempt once, never refunded again), nothing
    runs twice, the edits and the window stay, and the task resumes from the edits after the reset."""
    seen: list[str] = []
    rig = cli_rig(repo, state_dir, config=long_waits(max_launches_per_task=1),
                  plan={TASK: [partial(repo, limited()), resumes(repo, seen)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    fired = crash_once(monkeypatch, StateStore, "save_record", lambda a, _k: a[0] == "scheduling"
                       and getattr(a[1], "in_flight", 1) is None and getattr(a[1], "subscription", None))
    with pytest.raises(SimulatedCrash):
        rig.service(max_cycles=10).run()
    assert fired and rig.sched(TASK).in_flight["launch"] == 1 and not rig.sched(TASK).exempt
    for restart in (1, 2):  # the first settles launch 1 from its evidence; the second finds nothing to do
        rig.clock.now = T0 + 60 * restart  # each restart well before the retry is due (an idle cycle moves the clock)
        rig.service(max_cycles=1).run()
        rec = rig.sched(TASK)
        assert (rec.in_flight, rec.launches, rec.exempt, ordinary_used(rec)) == (None, 1, [1], 0)
        assert (rec.subscription["notices"], rec.subscription["pending"], rec.next_attempt_at) == (1, True, RETRY)
        assert len(rig.log) == 1 and (repo / PARTIAL).read_text(encoding="utf-8") == "PARTIAL = 1\n"
    assert [h["charge"] for h in rig.sched(TASK).history] == ["exempt"]
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert seen == ["PARTIAL = 1\n"] and times(rig) == [T0, RETRY] and started_launches(rig) == [1, 2]
    assert (rec.launches, rec.exempt, ordinary_used(rec)) == (2, [1], 1) and rig.task(TASK).state is TaskState.VERIFIED
    assert committed(repo, PARTIAL) == "PARTIAL = 1\nDONE = True\n"


def test_a_crash_between_the_settlement_and_the_tasks_transition_is_completed_once(
        repo: Path, state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    crash_once(monkeypatch, StateStore, "save_task", lambda a, _k: a[0].state is TaskState.READY
               and a[0].history[-1].reason.startswith("worker service: retry scheduled"))
    with pytest.raises(SimulatedCrash):
        rig.service(max_cycles=10).run()
    rec = rig.sched(TASK)
    assert rig.task(TASK).state is TaskState.FAILED and rec.in_flight is None  # the settlement is durable
    assert (rec.exempt, rec.subscription["notices"], rec.next_attempt_at) == ([1], 1, RETRY)
    rig.service(max_cycles=1).run()  # the restart completes the transition, then waits
    assert rig.task(TASK).state is TaskState.READY and len(rig.events("worker-settlement-completed")) == 1
    assert len(rig.log) == 1 and rig.sched(TASK).subscription["notices"] == 1  # no early retry, nothing counted twice
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    assert times(rig) == [T0, RETRY] and len(rig.events("worker-settlement-completed")) == 1
    assert rig.sched(TASK).exempt == [1] and rig.sched(TASK).history[-1]["category"] == "success"


def test_a_crash_before_the_settlements_event_loses_only_the_event(repo: Path, state_dir: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    crash_once(monkeypatch, StateStore, "append_event", lambda a, _k: a[0] == "worker-subscription-unavailable")
    with pytest.raises(SimulatedCrash):
        rig.service(max_cycles=10).run()
    assert rig.task(TASK).state is TaskState.READY and rig.sched(TASK).exempt == [1]
    rig.service(until=state_is("AVAILABLE"), max_cycles=20).run()
    assert times(rig) == [T0, RETRY] and rig.sched(TASK).subscription["notices"] == 1


def test_a_crash_while_completing_a_settlement_is_idempotent(repo: Path, state_dir: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    crash_once(monkeypatch, StateStore, "save_task", lambda a, _k: a[0].state is TaskState.READY
               and a[0].history[-1].reason.startswith("worker service: retry scheduled"))
    with pytest.raises(SimulatedCrash):
        rig.service(max_cycles=10).run()
    crash_once(monkeypatch, StateStore, "append_event", lambda a, _k: a[0] == "worker-settlement-completed")
    with pytest.raises(SimulatedCrash):
        rig.service(max_cycles=10).run()
    assert rig.task(TASK).state is TaskState.READY  # the transition landed, its event did not
    rig.service(until=state_is("AVAILABLE"), max_cycles=20).run()
    assert times(rig) == [T0, RETRY] and rig.sched(TASK).exempt == [1] and rig.sched(TASK).launches == 2


def test_a_duplicate_settlement_is_never_applied_twice(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    head = rig.coord.git.rev_parse("refs/heads/feature/w4")
    assert begin_launch(rig.coord, rig.task(TASK), head, instance="i", worker_id="w", per_attempt=2) == (1, "i.1")
    service = rig.service()
    for _ in range(3):
        service._apply(TASK, structured(), 1)
    rec = rig.sched(TASK)
    assert (rec.exempt, rec.subscription["notices"], rec.attempts, len(rec.history)) == ([1], 1, {SUBSCRIPTION: 1}, 1)
    assert len(rig.events("worker-subscription-unavailable")) == 1


def test_an_in_flight_launch_written_by_older_code_is_never_exempted(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    store = rig.coord.store
    with store.transaction():  # the pre-#102 write-ahead: no baseline
        rec = load_scheduling(store, rig.task(TASK))
        rec.launches = 1
        rec.in_flight = {"launch": 1, "instance": "old", "started_at": "2026-01-01T00:00:00Z", "tag": "old.1",
                         "worker_id": "w"}
        store.save_record("scheduling", rec)
        store.append_event("worker-agent-started", task=TASK, role="backend", agent="claude", launch=1, model="opus",
                           structured=True)
    rig.spawn(TASK, 1).wait()
    rig.service(max_cycles=1).run()
    rec = rig.sched(TASK)
    assert rec.history[-1]["category"] == SUBSCRIPTION and not rec.exempt and ordinary_used(rec) == 1
    assert rec.history[-1]["charge"] == "ordinary: no baseline was recorded with its write-ahead"


# -- 5. records and configurations -------------------------------------------------------------------------------------

def legacy_record(**overrides: Any) -> dict[str, Any]:
    """What the pre-#102 code wrote for a task waiting after three subscription notices."""
    return {"schema_version": 1, "task_id": TASK, "feature_id": "w4", "launches": 4, "revision": 7,
            "attempts": {SUBSCRIPTION: 3, TRANSIENT: 1}, "next_attempt_at": T0 + 600, "attention": None,
            "waiting": {"category": SUBSCRIPTION, "reason": "limit", "since": iso(T0 - 300), "until": iso(T0 + 600)},
            "in_flight": None, "history": [
                {"at": iso(T0 - 2700), "launch": 1, "category": SUBSCRIPTION, "reason": "l", "state": "failed"},
                {"at": iso(T0 - 1800), "launch": 2, "category": TRANSIENT, "reason": "t", "state": "failed"},
                {"at": iso(T0 - 1200), "launch": 3, "category": SUBSCRIPTION, "reason": "l", "state": "failed"},
                {"at": iso(T0 - 300), "launch": 4, "category": SUBSCRIPTION, "reason": "l", "state": "failed"}],
            **overrides}


def test_an_older_record_is_read_conservatively_and_written_back_compatibly() -> None:
    rec = Scheduling.from_dict(legacy_record())
    assert (rec.launches, rec.charge_base, rec.exempt, rec.subscription, ordinary_used(rec)) == (4, 0, [], None, 4)
    assert set(rec.to_dict()) <= LEGACY_FIELDS  # untouched by Issue #102: an older reader still reads it
    view = budget_view(rec, worker(), T0)
    assert (view["total_launches"], view["ordinary_used"], view["subscription"]) == (4, 4, None)


def test_an_older_records_subscription_count_seeds_the_window() -> None:
    rec = Scheduling.from_dict(legacy_record())
    rec.launches, rec.in_flight = 5, {"launch": 5, "baseline": {"repair": False}}
    apply_outcome(rec, task_with(TaskState.FAILED, "x"), without_progress(structured()), worker(), T0 + 600, 5)
    assert rec.exempt == [5] and ordinary_used(rec) == 4  # launches 1-4 are never exempted afterwards
    assert (rec.subscription["notices"], rec.subscription["since_epoch"], rec.subscription["legacy"]) == (
        4, T0 - 2700, True)  # the earliest notice it still shows; three earlier notices counted
    assert rec.subscription["deadline_epoch"] == T0 - 2700 + 7 * DAY
    data = rec.to_dict()
    assert Scheduling.from_dict(data) == rec and {"charge_base", "exempt", "subscription"} & set(data)


@pytest.mark.parametrize("change,match", [
    ({"exempt": [3, 2]}, "exempt"), ({"exempt": [2, 2]}, "exempt"), ({"exempt": [5]}, "exempt"),
    ({"exempt": [1], "charge_base": 1}, "exempt"), ({"exempt": [True]}, "exempt"),
    ({"charge_base": 5}, "charge_base"), ({"charge_base": -1}, "charge_base"), ({"launches": "4"}, "launches"),
    ({"subscription": {"since_epoch": T0}}, "malformed"), ({"subscription": []}, "malformed"),
    ({"subscription": {"since_epoch": T0, "deadline_epoch": T0 - 1, "notices": 1, "max_rechecks": 36,
                       "pending": True}}, "malformed"),
    ({"surprise": 1}, "unknown fields"), ({"schema_version": 2}, "unsupported schema"),
])
def test_the_strict_reader_refuses_malformed_budget_fields(change: dict, match: str) -> None:
    with pytest.raises(StateDirError, match=match):
        Scheduling.from_dict(legacy_record(**change))


def test_an_unreadable_record_holds_only_its_task(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    atomic_write_json(rig.coord.store.root / "scheduling" / f"{TASK}.json", legacy_record(exempt=[9]))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=5).run()
    assert not rig.log and not rig.events("worker-agent-started")


def test_the_configuration_is_strict_and_keeps_explicit_overrides() -> None:
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert config_from_mapping(data) == default_config()  # the documented example equals the built-in
    assert data["worker"]["retry"]["subscription"] == {"enabled": True, "recheck_interval_seconds": 900,
                                                        "max_rechecks": 36, "max_wait_seconds": 604800,
                                                        "shared": False}  # Issue #104: documented, off
    del data["worker"]["retry"]["subscription"]["max_wait_seconds"]  # an existing configuration without the key
    data["worker"]["retry"]["subscription"]["max_rechecks"] = 16      # and its explicit pre-#102 budget
    loaded = config_from_mapping(data).worker
    assert (loaded.subscription_max_rechecks, loaded.subscription_max_wait_seconds) == (16, 604800)
    for value, match in ((3599, "3600..691200"), (8 * DAY + 1, "3600..691200"), ("7d", "integer"),
                         (True, "integer")):
        bad = json.loads(json.dumps(data))
        bad["worker"]["retry"]["subscription"]["max_wait_seconds"] = value
        with pytest.raises(ConfigError, match=match):
            config_from_mapping(bad)
    data["worker"]["retry"]["subscription"]["max_wait_seconds"] = 2 * DAY
    assert config_from_mapping(data).worker.subscription_max_wait_seconds == 2 * DAY


# -- 6. reporting ------------------------------------------------------------------------------------------------------

def test_status_health_waiting_and_attention_show_the_budgets(repo: Path, state_dir: Path,
                                                              capsys: pytest.CaptureFixture[str],
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    rig = cli_rig(repo, state_dir, config=long_waits(subscription_max_rechecks=1), plan={TASK: [limited(None)] * 3})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(max_cycles=1).run()
    rig.clock.now = T0  # the commands read the time as the service would (the simulated clock)
    monkeypatch.setattr("feature_coordinator.service_commands.time", SimpleNamespace(time=lambda: rig.clock.now))
    base = ["--repo", str(rig.coord.root), "--state-dir", str(rig.coord.store.root)]
    capsys.readouterr()
    assert cli_main([*base, "worker", "waiting"]) == 0 and cli_main([*base, "worker", "status"]) == 0
    out = capsys.readouterr().out
    expected = (f"launches 1 (ordinary 0/10, 10 left; subscription-exempt 1); subscription rechecks 0/1 (1 left), "
                f"first notice {iso(T0)}, deadline {iso(T0 + 7 * DAY)}")
    assert out.count(expected) == 2 and f"next retry {iso(T0 + RECHECK)}" in out
    assert cli_main([*base, "worker", "health", "--json"]) == 0  # healthy waiting: its budget is not used up
    budget = json.loads(capsys.readouterr().out)["tasks"][0]["budget"]
    assert budget == {"total_launches": 1, "ordinary_used": 0, "ordinary_limit": 10, "ordinary_remaining": 10,
                      "exempt_launches": 1, "subscription": {
                          "first_notice": iso(T0), "deadline": iso(T0 + 7 * DAY), "notices": 1, "rechecks_used": 0,
                          "rechecks_limit": 1, "rechecks_remaining": 1, "next_retry": iso(T0 + RECHECK),
                          "elapsed_seconds": 0, "remaining_seconds": 7 * DAY, "pending": True, "expired": False,
                          "exhausted": None, "refused": None, "legacy": False, "unverified": False}}
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()  # the only recheck: still exhausted
    rig.clock.now = T0 + RECHECK
    report = health_report(rig.coord.store, rig.config, rig.clock.now)
    assert not report["healthy"] and not report["waiting"] and report["tasks"][0]["status"] == "needs-attention"
    assert cli_main([*base, "worker", "attention"]) == 1 and cli_main([*base, "worker", "health"]) == 1
    out = capsys.readouterr().out
    assert "NOT healthy" in out
    assert "subscription rechecks 1/1 (0 left)" in out and "EXHAUSTED: the subscription stayed unavailable" in out
    assert "worker reset-retries" in out
    assert cli_main([*base, "worker", "waiting"]) == 0 and "nothing is waiting" in capsys.readouterr().out


def test_the_budget_line_names_every_bound() -> None:
    rec = flying(1)
    apply_outcome(rec, task_with(TaskState.FAILED, "x"), without_progress(structured(RESET)), worker(), T0, 1)
    rec.in_flight = None
    line = budget_line(budget_view(rec, worker(), T0 + 60))
    assert line == (f"launches 1 (ordinary 0/10, 10 left; subscription-exempt 1); subscription rechecks 0/36 (36 left)"
                    f", first notice {iso(T0)}, deadline {iso(T0 + 7 * DAY)} ({7 * DAY - 60}s left); next retry "
                    f"{iso(RESET + 60)}")


# -- 7. Automatic PR Repair and the other subscription budgets ------------------------------------------------------

def test_the_ai_review_and_the_planner_keep_their_own_budgets() -> None:
    config = default_config()
    tight = dataclasses.replace(config, worker=worker(subscription_max_rechecks=1, subscription_max_wait_seconds=HOUR))
    limit = SubscriptionLimit(NOTICE)
    for cfg in (config, tight):  # the task's settings never bound a review or a plan request
        entry_wait, problem = review_wait({"subscription_wait": {"since_epoch": T0, "notices": 20}}, limit,
                                          T0 + 2 * DAY, cfg)
        assert not problem and entry_wait["notices"] == 21
        request_wait, problem = planning_wait({"subscription_wait": {"since_epoch": T0, "notices": 20}}, limit,
                                              T0 + 2 * DAY, cfg, "sha")
        assert not problem and request_wait["notices"] == 21
    github = config.github
    assert (github.review.subscription_max_rechecks, github.planning.subscription_max_rechecks) == (36, 36)


def test_a_task_never_feeds_the_reviewer_or_planner_cooldowns(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    assert rig.coord.store.get_flag("review-subscription") is None and not rig.coord.store.list_records("plan")


def test_a_repair_launch_is_marked_and_never_exempted(repo: Path, state_dir: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    from feature_coordinator import service as service_module  # pylint: disable=import-outside-toplevel
    from feature_coordinator.model import FeatureState  # pylint: disable=import-outside-toplevel
    feature = rig.coord.store.load_feature("w4")
    monkeypatch.setattr(service_module, "count_launch", lambda *_a: True)  # the repair attempt counted it (W4.8.1)
    with rig.coord.store.transaction():
        feature.state = FeatureState.REVIEW
        rig.coord.store.save_feature(feature)
    head = rig.coord.git.rev_parse("refs/heads/feature/w4")
    assert begin_launch(rig.coord, rig.task(TASK), head, instance="i", worker_id="w", per_attempt=2) == (1, "i.1")
    rec = rig.sched(TASK)
    assert rec.in_flight["baseline"]["repair"] is True
    outcome = without_progress(structured())
    assert exemption_problem(rec, outcome, 1) == "a repair agent's launch (github.repair budget)"


@pytest.mark.usefixtures("follows")
@pytest.mark.parametrize("edits", [False, True], ids=["no-edits", "partial-edits"])
def test_a_repair_agents_subscription_limits_stay_within_the_repair_cap(repo: Path, state_dir: Path,
                                                                        github_origin: Path, edits: bool,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """W4.8.1 unchanged: a repair agent that keeps hitting a verified Claude Code limit gets no exemption and no extra
    launch — its attempt's own two launches (never refunded) end it, with the production `max_launches_per_task: 1`;
    also when it left partial edits within its paths first (they are not progress, but a repair is never exempt)."""
    rig = PubRig(repo, state_dir, github_origin, config=repair_config(worker={"max_launches_per_task": 1}))
    _number, task_id, feature_id, _pr, old = requested(rig)
    agent(rig, task_id)
    with rig.store.transaction():  # the original run used the task's whole ordinary budget (production: 1)
        rig.store.save_record("scheduling", dataclasses.replace(load_scheduling(rig.store, rig.store.load_task(
            task_id)), launches=1))
    runner = rig.runners["cli"]
    monkeypatch.setattr(runner, "reports_limits", True, raising=False)  # a Claude Code CLI runner (Issue #100)
    repair_edit = repo / "cli/src/repair_partial.py"

    def run(_request: RunRequest) -> RunResult:
        if edits:
            with repair_edit.open("a", encoding="utf-8") as handle:
                handle.write("PARTIAL = 1\n")
        return limited(None)
    monkeypatch.setattr(runner, "run", run)
    service = rig.service(until=lambda s: bool(repair_attention(rig, task_id)), max_cycles=250)
    assert service.run() == 0, rig.out[-20:]
    assert service.launched == [(task_id, 2), (task_id, 3)] and last(rig, feature_id)["launches"] == 2
    assert "launch budget exhausted (2 of 2) for repair attempt 1" in repair_attention(rig, task_id)["reason"]
    rec = load_scheduling(rig.store, rig.store.load_task(task_id))
    limits = [h for h in rec.history if h["category"] == SUBSCRIPTION]
    assert len(limits) == 2 and not rec.exempt and ordinary_used(rec) == 3
    assert {h["charge"] for h in limits} == {"ordinary: a repair agent's launch (github.repair budget)"}
    assert rig.candidate(feature_id).head_sha == old  # nothing was pushed
    assert repair_edit.exists() is edits
    assert not edits or repair_edit.read_text(encoding="utf-8").count("PARTIAL") == 2  # both launches' edits kept


def test_the_documented_rollback_leaves_records_older_code_reads_conservatively(repo: Path, state_dir: Path) -> None:
    """worker-autonomy.md §7.2, step 3, run exactly as documented on a real state directory."""
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None), limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=30).run()
    path = rig.coord.store.root / "scheduling" / f"{TASK}.json"
    before = json.loads(path.read_text(encoding="utf-8"))
    assert {"exempt", "subscription"} <= set(before) and not set(before) <= LEGACY_FIELDS
    doc = (Path(__file__).resolve().parents[2] / "docs_agents/coordination/worker-autonomy.md").read_text("utf-8")
    script = doc.split("python3 - STATE <<'EOF'\n", 1)[1].split("   EOF\n", 1)[0]
    script = "\n".join(line[3:] for line in script.splitlines())  # the block is indented in its list item
    runner = state_dir.parent / "rollback.py"
    runner.write_text(script + "\n", encoding="utf-8")
    done = subprocess.run([sys.executable, "-I", str(runner), str(rig.coord.store.root)], check=True,
                          capture_output=True, text=True)
    assert done.stdout.strip() == f"stripped {TASK}.json"
    after = json.loads(path.read_text(encoding="utf-8"))
    assert set(after) <= LEGACY_FIELDS and after == {k: v for k, v in before.items() if k in LEGACY_FIELDS}
    rec = Scheduling.from_dict(after)  # read back (also by this code): every launch charged again
    assert (rec.launches, ordinary_used(rec), rec.exempt, rec.subscription) == (3, 3, [], None)


UNAVAILABLE = RunResult("claude", "unavailable", error="'claude' is not installed")


def test_the_window_survives_a_temporarily_unavailable_provider(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited(None), UNAVAILABLE, limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("AVAILABLE"), max_cycles=60).run()
    rec = rig.sched(TASK)
    assert [h["category"] for h in rec.history] == [SUBSCRIPTION, TRANSIENT, SUBSCRIPTION, "success"]
    assert (rec.subscription["since_epoch"], rec.subscription["notices"], rec.exempt) == (T0, 2, [1, 3])
    assert ordinary_used(rec) == 2  # the unavailable launch is an ordinary one


def test_a_retry_after_an_unavailable_provider_still_respects_the_deadline(repo: Path, state_dir: Path) -> None:
    """The transient retry would start after the window's deadline: it never starts (the retry is still pending)."""
    config = short_window(transient_initial_delay_seconds=4000, transient_max_delay_seconds=4000)
    rig = cli_rig(repo, state_dir, config=config, plan={TASK: [limited(None), UNAVAILABLE, limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=30).run()
    rec = rig.sched(TASK)
    assert times(rig) == [T0, T0 + RECHECK] and rec.attention["category"] == SUBSCRIPTION
    assert "recovery window ended" in rec.attention["reason"] and rec.subscription["notices"] == 1


def test_a_cancelled_retry_and_a_restart_after_the_deadline_never_retry(repo: Path, state_dir: Path) -> None:
    """`worker stop` cancels the pending retry's launch; the service is started again after the window's deadline."""
    rig = cli_rig(repo, state_dir, config=short_window(),
                  plan={TASK: [limited(None), RunResult("claude", "cancelled", error="stopped"), limited(None)]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(until=lambda s: CANCELLED in [h["category"] for h in rig.sched(TASK).history], max_cycles=20).run()
    assert times(rig) == [T0, T0 + RECHECK] and rig.sched(TASK).subscription["pending"] is True
    rig.clock.now = T0 + HOUR + 1
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert len(rig.log) == 2 and "recovery window ended" in rec.attention["reason"]


def test_an_uninspectable_checkout_keeps_the_ordinary_charge(repo: Path, state_dir: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    from feature_coordinator import service as service_module  # pylint: disable=import-outside-toplevel
    real, calls = service_module._outside, []

    def flaky(coord: Any, task: Any) -> Any:  # the baseline is taken; the settlement cannot read the checkout
        calls.append(task.id)
        if len(calls) > 1:
            raise subprocess.CalledProcessError(128, ["git", "status"])
        return real(coord, task)
    monkeypatch.setattr(service_module, "_outside", flaky)
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})
    rig.activate(TaskSpec("api", "backend", "API"))
    rig.service(max_cycles=1).run()
    rec = rig.sched(TASK)
    assert rec.history[-1]["category"] == SUBSCRIPTION and not rec.exempt and ordinary_used(rec) == 1
    assert rec.history[-1]["charge"].startswith("ordinary: its workspace is not verified: the checkout could not be "
                                                "inspected")


def test_progress_is_only_judged_against_the_launch_in_flight(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    head = rig.coord.git.rev_parse("refs/heads/feature/w4")
    begin_launch(rig.coord, rig.task(TASK), head, instance="i", worker_id="w", per_attempt=2)
    assert PROGRESS not in with_progress(rig.coord, TASK, structured(), 2).evidence  # launch 1 is in flight
    evidence = with_progress(rig.coord, TASK, structured(), 1).evidence
    assert (evidence[WORKSPACE], evidence[PROGRESS]) == ([], [])
    assert PROGRESS not in with_progress(rig.coord, TASK, Outcome(SUBSCRIPTION, "usage limit reached"), 1).evidence


def test_completing_a_settlement_never_overrides_attention(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    store = rig.coord.store
    with store.transaction():  # a hand-edited record: a wait AND attention on a FAILED task
        task = rig.task(TASK)
        transition_task(task, TaskState.IN_PROGRESS, "test")
        transition_task(task, TaskState.FAILED, "test")
        store.save_task(task)
        rec = load_scheduling(store, task)
        rec.next_attempt_at, rec.waiting = T0, {"category": SUBSCRIPTION, "reason": "r", "since": iso(T0)}
        rec.attention = {"category": SUBSCRIPTION, "reason": "held", "since": iso(T0), "action": "a"}
        store.save_record("scheduling", rec)
    assert not finish_retry(store, rig.task(TASK), rig.sched(TASK))
    assert rig.task(TASK).state is TaskState.FAILED and not rig.events("worker-settlement-completed")


def test_completing_a_settlement_reads_the_records_again_before_it_decides(repo: Path, state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir)
    rig.activate(TaskSpec("api", "backend", "API"))
    store = rig.coord.store
    with store.transaction():
        task = rig.task(TASK)
        transition_task(task, TaskState.IN_PROGRESS, "test")
        transition_task(task, TaskState.FAILED, "test")
        store.save_task(task)
        rec = load_scheduling(store, task)
        rec.next_attempt_at, rec.waiting = T0, {"category": SUBSCRIPTION, "reason": "r", "since": iso(T0)}
        store.save_record("scheduling", rec)
    read_before = rig.task(TASK), rig.sched(TASK)  # due, as the cycle read them...
    with store.transaction():                      # ...and held for an operator meanwhile
        rec.attention = {"category": SUBSCRIPTION, "reason": "held", "since": iso(T0), "action": "a"}
        store.save_record("scheduling", rec)
    assert not finish_retry(store, *read_before)
    assert rig.task(TASK).state is TaskState.FAILED and not rig.events("worker-settlement-completed")
