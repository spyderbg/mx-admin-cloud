"""Issue #96: the Feature Planner waits for an exhausted Claude Code subscription and resumes the SAME authorized plan
request by itself (planning_subscription.py, intake_plan.py, planner.py).

Fake planner results, the mock tracker as GitHub and deterministic clocks. The real Issue #95 failure (2026-11-28,
Claude Code 2.1.332: "You've hit your 5-hour limit · resets 1:50pm (Europe/Sofia)") is replayed through the real
ClaudeCodePlanner, and its recognized limit through the real planning pass. No real subscription is used.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from feature_coordinator import plan_digest as pd
from feature_coordinator import service_commands
from feature_coordinator.autonomy import iso, new_service_record, planning_hooks, write_control
from feature_coordinator.service_commands import health_report
from feature_coordinator.cli import EXAMPLE_CONFIG
from feature_coordinator.cli import main as cli_main
from feature_coordinator.config import config_from_mapping, default_config
from feature_coordinator.errors import ConfigError
from feature_coordinator.intake import feature_id_for, load_intake
from feature_coordinator.intake_poll import IntakePoller
from feature_coordinator.issue_sync import SimulatedCrash
from feature_coordinator.launchers import RunnerProbe
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.native_backend import SubscriptionCheck
from feature_coordinator.planner import ClaudeCodePlanner, PlannerRequest, PlannerResult
from feature_coordinator.planning import PlanRecord
from feature_coordinator.planning_subscription import (
    SUBSCRIPTION_ATTENTION,
    WAITING_SUBSCRIPTION,
    cooldown,
    limit_of,
    plan_wait,
    planning_view,
    recovery_enabled,
)
from feature_coordinator.providers import ProviderKind
from feature_coordinator.review_worker import idle_state
from feature_coordinator.subscription_limit import SubscriptionLimit
from feature_coordinator.supervisor import Supervision

from test_fc_intake import OPERATOR, outside
from test_fc_issue_planning import SINGLE, FakePlanner, PlanRig, planning_config, prig  # pylint: disable=unused-import

T0 = 1795859925.0      # 2026-11-28T09:58:45Z: when the planner of Issue #95 hit the limit
RESET = 1795866600.0   # 2026-11-28T11:50:00Z = 1:50pm Europe/Sofia: the reset Claude Code reported
NOTICE = "You've hit your 5-hour limit · resets 1:50pm (Europe/Sofia)"
INVALID = {"feature": {"title": "x", "summary": "x", "acceptance_criteria": ["x"]},
           "tasks": [{"id": "t", "title": "t", "role": "automation", "instructions": "x", "acceptance_criteria": ["x"],
                      "paths": ["x"], "depends_on": [], "gates": []}], "attention": None}


def issue95_events(*, epochs: bool = True, api_error: bool = True, text: str = NOTICE,
                   is_error: bool = True) -> list[dict[str, Any]]:
    """Claude Code's stream-json output of the planner run of Issue #95 (the fields that matter, as recorded)."""
    info = {"status": "rejected", "resetsAt": int(RESET), "rateLimitType": "five_hour", "overageStatus": "rejected",
            "isUsingOverage": False}
    events: list[dict[str, Any]] = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5",
                                     "apiKeySource": "none", "claude_code_version": "2.1.332"}]
    if epochs:
        events.append({"type": "rate_limit_event", "rate_limit_info": info})
    synthetic: dict[str, Any] = {"type": "assistant", "timestamp": "2026-11-28T09:58:45.266Z",
                                 "message": {"model": "<synthetic>", "role": "assistant",
                                             "content": [{"type": "text", "text": text}]}}
    if api_error:
        synthetic.update(is_api_error_message=True, error="rate_limit", api_error="usage_limit_reached",
                         **({"api_error_params": {"rate_limit_info": info}} if epochs else {}))
    events.append(synthetic)
    result: dict[str, Any] = {"type": "result", "subtype": "success", "is_error": is_error, "num_turns": 1,
                              "result": text, "terminal_reason": "api_error", "total_cost_usd": 0}
    if api_error:
        result.update(api_error_status=429, api_error_type="rate_limit_error", api_error="usage_limit_reached")
    events.append(result)
    return events


def real_planner(config: Any, tmp_path: Path, events: list[dict[str, Any]], *, exit_code: int = 1,
                 auth: SubscriptionCheck | None = None) -> ClaudeCodePlanner:
    probe = RunnerProbe("claude", ProviderKind.CLAUDE_CODE, "claude", "/usr/bin/claude", "2.1.332")

    def run(argv, *, cwd, env, stdout_path, **kwargs):
        del argv, cwd, env, kwargs
        stdout_path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        return Supervision("exited", exit_code, 0.3, 4242)
    return ClaudeCodePlanner(config, probe=lambda _p: probe, run=run, clock=lambda: T0,
                             auth_check=lambda *_a, **_k: auth or SubscriptionCheck(True, "claude.ai subscription"),
                             environ={"PATH": "/usr/bin", "HOME": str(tmp_path)})


def limited(reset: float | None = RESET) -> PlannerResult:
    """What ClaudeCodePlanner returns for Issue #95's run (reset None: no reliable reset time)."""
    limit = SubscriptionLimit(NOTICE, "five_hour", reset, "cli-epoch" if reset else "", ("result.api_error",))
    return PlannerResult("failed", error=f"Claude Code reported an error: {NOTICE}",
                         details={"auth": "claude.ai subscription", "subscription_limit": limit.to_dict()})


def recovery(**planning: Any):
    return planning_config(subscription_recovery=True, **planning)


def rig_for(repo: Path, state_dir: Path, *results: Any, config=None) -> PlanRig:
    rig = PlanRig(repo, state_dir, config=config or recovery(), planner=FakePlanner(*results))
    rig.now = T0
    return rig


def at(rig: PlanRig, when: float, *, apply: bool = True, faults: tuple[str, ...] = ()) -> Any:
    rig.now = when
    return rig.poll(apply=apply, faults=faults)


def wait_of(rig: PlanRig, number: int) -> dict[str, Any]:
    return (rig.plan_record(number).request or {}).get("subscription_wait") or {}


def attention_notices(rig: PlanRig, number: int) -> list[str]:
    return [c for c in rig.own_comments(number) if "Plan needs an operator" in c]


@pytest.fixture
def lrig(repo: Path, state_dir: Path) -> PlanRig:
    """Recovery on; the planner hits Issue #95's limit once, then plans."""
    return rig_for(repo, state_dir, limited(), SINGLE)


# -- 1. recognition: the real planner, trusted CLI fields only ---------------------------------------------------------

def test_the_real_planner_reports_issue95s_limit_as_a_failed_run(tmp_path: Path) -> None:
    result = real_planner(recovery(), tmp_path, issue95_events()).plan(
        PlannerRequest("issue-95", 95, "plan it", {"type": "object"}, tmp_path / "runs", 60))
    limit = limit_of(result)
    assert result.status == "failed" and NOTICE in result.error and limit is not None
    assert (limit.reset_at, limit.reset_source, limit.limit_type) == (RESET, "cli-epoch", "five_hour")


def test_a_human_readable_reset_is_read_in_its_time_zone(tmp_path: Path) -> None:
    result = real_planner(recovery(), tmp_path, issue95_events(epochs=False)).plan(
        PlannerRequest("issue-95", 95, "p", {}, tmp_path / "runs", 60))
    limit = limit_of(result)
    assert limit is not None and (limit.reset_at, limit.reset_source) == (RESET, "cli-text")


@pytest.mark.parametrize("events", [
    issue95_events(is_error=False),                                  # model text that SAYS so is not a limit
    issue95_events(api_error=False, epochs=False),                   # an uncorroborated notice
    [*issue95_events()[:1], {"type": "result", "is_error": True, "result": "Invalid API key",
                             "api_error": "authentication_error", "api_error_status": 401}],
    [*issue95_events()[:1], {"type": "result", "is_error": True, "result": "Rate limited, retry",
                             "api_error_type": "rate_limit_error", "api_error_status": 429}],
], ids=["model-text", "uncorroborated", "authentication", "transient-429"])
def test_other_failures_are_never_a_subscription_limit(tmp_path: Path, events: list[dict[str, Any]]) -> None:
    result = real_planner(recovery(), tmp_path, events).plan(PlannerRequest("issue-1", 1, "p", {}, tmp_path / "r", 60))
    assert limit_of(result) is None


def test_session_checks_still_come_first(tmp_path: Path) -> None:
    keyed = [{**issue95_events()[0], "apiKeySource": "ANTHROPIC_API_KEY"}, *issue95_events()[1:]]
    result = real_planner(recovery(), tmp_path, keyed).plan(PlannerRequest("issue-1", 1, "p", {}, tmp_path / "r", 60))
    assert result.status == "failed" and "API key" in result.error and limit_of(result) is None
    refused = real_planner(recovery(), tmp_path, issue95_events(),
                           auth=SubscriptionCheck(False, "API key", "API key in use"))
    assert refused.plan(PlannerRequest("issue-1", 1, "p", {}, tmp_path / "r2", 60)).status == "unavailable"


def test_issue95_end_to_end_through_the_real_planner(repo: Path, state_dir: Path, tmp_path: Path) -> None:
    rig = rig_for(repo, state_dir, SINGLE)
    rig.planner = real_planner(rig.config, tmp_path, issue95_events())  # type: ignore[assignment]
    number = rig.issue()
    rig.request_plan(number)
    report = at(rig, T0)
    record, wait = rig.plan_record(number), wait_of(rig, number)
    assert record.status == "planning" and record.attempts == 0 and not record.handled_requests
    assert (wait["until_epoch"], wait["reliable"], wait["notices"], wait["resumed_at"]) == (RESET + 60, True, 1, None)
    assert (wait["provider"], wait["model"], wait["message"]) == ("claude", "opus", NOTICE)
    assert pd.LABEL_PLAN in rig.labels(number) and not rig.plan_comments(number) and not rig.own_comments(number)
    assert any("no attempt was used" in w for w in report.waiting) and report.ok


# -- 2. timing ------------------------------------------------------------------------------------------------------

def test_a_missing_reset_time_waits_the_conservative_interval(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(None), SINGLE)
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    wait = wait_of(rig, number)
    assert wait["until_epoch"] == T0 + 900 and wait["reliable"] is False
    assert not at(rig, T0 + 899).plans and len(rig.planner.requests) == 1
    assert at(rig, T0 + 900).plans and len(rig.planner.requests) == 2


def test_a_limit_that_resets_after_more_than_five_hours_still_resumes(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(None))
    number = rig.issue()
    rig.request_plan(number)
    reset, now = T0 + 5 * 3600 + 1800, T0
    for _ in range(40):  # bounded: a wait that stops moving ends the loop, and the assertions below fail
        if now >= reset:
            break
        at(rig, now)
        now = max(now + 1, wait_of(rig, number)["until_epoch"])
    assert wait_of(rig, number)["notices"] == 22 and rig.plan_record(number).status == "planning"
    rig.planner.results = [SINGLE]
    report = at(rig, now)
    record = rig.plan_record(number)
    assert report.plans and record.status == "published" and [v["version"] for v in record.versions] == [1]
    assert len(rig.plan_comments(number)) == 1 and rig.labels(number) == {pd.LABEL_READY} and record.attempts == 0


def test_the_default_budget_covers_nine_hours_and_is_planning_s_own() -> None:
    config = recovery()
    assert (config.github.planning.subscription_max_rechecks, config.github.review.subscription_max_rechecks,
            config.worker.subscription_max_rechecks) == (36, 36, 36)  # Issue #102: the task policy's own 36
    request: dict[str, Any] = {}
    now, problem, notices = T0, "", 0
    while not problem and notices < 100:
        wait, problem = plan_wait(request, SubscriptionLimit(NOTICE), now, config, "spec")
        request, now, notices = {"subscription_wait": wait}, wait["until_epoch"], notices + 1
    assert notices == 37 and wait["last_at"] == iso(T0 + 9 * 3600) and "github.planning.subscription_max_rechecks 36" \
        in problem


# -- 3. the wait, the cooldown and the automatic resume -------------------------------------------------------------

def test_no_planner_request_before_the_reset_then_the_same_request_resumes(lrig: PlanRig) -> None:
    number = lrig.issue()
    event = lrig.request_plan(number)
    at(lrig, T0)
    for when in (T0 + 60, RESET, RESET + 59):  # nothing is logged while the cooldown is unchanged
        report = at(lrig, when)
        assert not report.lines() and len(lrig.planner.requests) == 1
        assert report.service_state()[0] == "WAITING"  # type: ignore[index]
    report = at(lrig, RESET + 60)
    record = lrig.plan_record(number)
    assert report.plans and len(lrig.planner.requests) == 2 and record.status == "published"
    assert record.request["id"] == event["id"] and record.versions[0]["request"]["id"] == event["id"]
    assert record.handled_requests == [event["id"]] and wait_of(lrig, number)["resumed_at"]
    assert len(lrig.plan_comments(number)) == 1 and lrig.labels(number) == {pd.LABEL_READY}
    assert load_intake(lrig.store, feature_id_for(number)) is None and not lrig.store.list_features()  # never approved
    kinds = [e["kind"] for e in lrig.store.events() if e["kind"].startswith("plan-")]
    assert kinds == ["plan-requested", "plan-subscription-wait", "plan-requested", "plan-proposed", "plan-published"]
    assert [e.get("resumed") for e in lrig.store.events() if e["kind"] == "plan-requested"] == [False, True]
    for later in (RESET + 3600, RESET + 7200):
        at(lrig, later)
    assert len(lrig.planner.requests) == 2 and len(lrig.plan_comments(number)) == 1


def test_the_cooldown_holds_every_other_plan_request(lrig: PlanRig) -> None:
    first = lrig.issue()
    lrig.request_plan(first)
    at(lrig, T0)
    second = lrig.issue(title="Another export", body="Export the other items as CSV, one line per item.")
    lrig.request_plan(second)
    at(lrig, T0 + 30)
    assert len(lrig.planner.requests) == 1 and lrig.plan_record(second) is None
    assert cooldown(lrig.store, T0 + 30)["issue"] == first  # type: ignore[index]
    at(lrig, RESET + 60)  # one planner run per poll: the first request resumes, the second follows
    at(lrig, RESET + 120)
    assert lrig.plan_record(first).status == lrig.plan_record(second).status == "published"
    assert len(lrig.planner.requests) == 3


def test_a_restart_during_the_cooldown_keeps_waiting(lrig: PlanRig) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    lrig.coord = lrig.make()  # a restarted service: nothing is carried in memory
    assert not at(lrig, T0 + 600).plans and len(lrig.planner.requests) == 1
    lrig.coord = lrig.make()
    assert at(lrig, RESET + 60).plans and len(lrig.planner.requests) == 2


def test_repeated_limits_are_bounded_and_end_in_durable_operator_attention(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(None), config=recovery(subscription_max_rechecks=2))
    number = rig.issue()
    event = rig.request_plan(number)
    now = T0
    for notice in (1, 2):
        at(rig, now)
        assert wait_of(rig, number)["notices"] == notice
        now = wait_of(rig, number)["until_epoch"]
    report = at(rig, now)
    record = rig.plan_record(number)
    assert record.status == "attention" and record.attention["kind"] == "subscription"
    assert "still exhausted after 2 recheck(s)" in record.attention["reason"] and event["id"] in record.handled_requests
    assert record.attempts == 0 and report.rejected and pd.LABEL_PLAN not in rig.labels(number)
    assert len(attention_notices(rig, number)) == 1 and "subscription is available" in attention_notices(rig, number)[0]
    assert report.service_state()[0] == "NEEDS_ATTENTION"  # type: ignore[index]
    for later in (now + 3600, now + 86400):  # no further planner request, ever: an operator decides
        at(rig, later)
    assert len(rig.planner.requests) == 3 and len(attention_notices(rig, number)) == 1
    rig.request_plan(number)  # the operator re-adds the label: a NEW request, planned as usual
    rig.planner.results = [SINGLE]
    assert at(rig, now + 86400 + 60).plans and rig.plan_record(number).status == "published"


def test_the_maximum_wait_bounds_the_request_even_with_rechecks_left(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(None),
                  config=recovery(subscription_max_rechecks=200, subscription_max_wait_seconds=3600))
    number = rig.issue()
    rig.request_plan(number)
    for notice in range(1, 5):  # 900 s rechecks: the 4th notice's next request is exactly 3600 s after the first
        at(rig, T0 + 900 * (notice - 1))
        assert rig.plan_record(number).status == "planning" and wait_of(rig, number)["notices"] == notice
    at(rig, T0 + 3600)  # the 5th: its next request would lie beyond the maximum wait
    record = rig.plan_record(number)
    assert record.status == "attention" and record.attention["kind"] == "subscription"
    assert "beyond the plan request's maximum wait of 3600s" in record.attention["reason"]
    assert len(rig.planner.requests) == 5 and len(attention_notices(rig, number)) == 1


def test_with_recovery_off_the_limit_uses_attempts_and_names_the_notice(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(), config=planning_config())  # subscription_recovery: false (default)
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    record = rig.plan_record(number)
    assert record.status == "attention" and NOTICE in record.attention["reason"] and "kind" not in record.attention
    assert len(rig.planner.requests) == 2 and not wait_of(rig, number) and cooldown(rig.store, T0) is None


def test_recovery_needs_the_workers_subscription_policy() -> None:
    assert recovery_enabled(recovery()) is True and recovery_enabled(planning_config()) is False
    config = recovery()
    for change in ({"retry_enabled": False}, {"subscription_enabled": False}):
        off = config.__class__(**{**config.__dict__, "worker": config.worker.__class__(
            **{**config.worker.__dict__, **change})})
        assert recovery_enabled(off) is False


# -- 4. authorization and binding before the resume -------------------------------------------------------------------

def test_changed_issue_text_stops_the_waiting_request(lrig: PlanRig) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    outside(lrig, number, body="A different specification: export everything as JSON instead.")
    report = at(lrig, T0 + 60)
    record = lrig.plan_record(number)
    assert record.status == "attention" and "changed while the plan request waited" in record.attention["reason"]
    assert report.rejected and len(lrig.planner.requests) == 1 and pd.LABEL_PLAN not in lrig.labels(number)
    at(lrig, RESET + 60)
    assert len(lrig.planner.requests) == 1 and not lrig.plan_comments(number)


def test_a_removed_or_replaced_label_event_never_resumes_the_old_request(lrig: PlanRig) -> None:
    number = lrig.issue()
    old = lrig.request_plan(number)
    at(lrig, T0)
    lrig.tracker.unlabel_as(number, pd.LABEL_PLAN, OPERATOR)
    at(lrig, RESET + 60)
    assert len(lrig.planner.requests) == 1  # removed: nothing is planned
    new = lrig.request_plan(number)          # re-added: a NEW request, by the ordinary rules
    report = at(lrig, RESET + 120)
    record = lrig.plan_record(number)
    assert report.plans and record.request["id"] == new["id"] != old["id"]
    assert record.versions[0]["request"]["id"] == new["id"] and old["id"] not in record.handled_requests
    assert len(lrig.plan_comments(number)) == 1


def test_a_label_replaced_during_the_cooldown_waits_for_it(lrig: PlanRig) -> None:
    number = lrig.issue()
    old = lrig.request_plan(number)
    at(lrig, T0)
    new = lrig.request_plan(number)  # removed and re-added while the subscription is exhausted
    at(lrig, T0 + 60)
    assert len(lrig.planner.requests) == 1 and lrig.plan_record(number).request["id"] == old["id"]
    at(lrig, RESET + 60)
    record = lrig.plan_record(number)
    assert record.request["id"] == new["id"] and record.versions[0]["request"]["id"] == new["id"]


def test_a_closed_issue_is_never_planned(lrig: PlanRig) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    lrig.tracker.close(number)
    at(lrig, RESET + 60)
    at(lrig, RESET + 3600)
    assert len(lrig.planner.requests) == 1 and not lrig.plan_comments(number)


def test_a_withdrawn_authorization_refuses_the_waiting_request(lrig: PlanRig) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    lrig.tracker.permissions[OPERATOR] = "read"
    report = at(lrig, RESET + 60)
    assert report.ignored and len(lrig.planner.requests) == 1 and pd.LABEL_PLAN not in lrig.labels(number)
    assert not lrig.plan_comments(number)


def test_a_changed_planning_model_is_never_substituted(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(), SINGLE)
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    rig.coord = rig.make(config=recovery(model="sonnet"))
    at(rig, RESET + 60)
    record = rig.plan_record(number)
    assert record.status == "attention" and "provider or model changed" in record.attention["reason"]
    assert len(rig.planner.requests) == 1


def test_an_approved_issue_is_never_planned_again(lrig: PlanRig) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    with lrig.store.transaction():  # stands in for an intake record written meanwhile (e.g. a legacy approval)
        lrig.store.save_record("intake", _intake_stub(lrig, number))
    report = at(lrig, RESET + 60)
    assert report.duplicates and len(lrig.planner.requests) == 1


def _intake_stub(rig: PlanRig, number: int) -> Any:
    from feature_coordinator.intake import IntakeRecord  # pylint: disable=import-outside-toplevel
    remote = rig.remote(number)
    fid = feature_id_for(number)
    return IntakeRecord(id=fid, issue_number=number, issue_id=remote.id, node_id=remote.node_id, url=remote.url,
                        issue_author=remote.author, title=remote.title, body=remote.body, digest="0" * 64, role="cli",
                        gates=[], task_id=f"{fid}.cli", approved_by=OPERATOR, approval_comment_id=1,
                        approval_comment_url="", approved_at="2026-11-28T10:00:00Z")


# -- 4b. the cooldown outlasts its request; reporting tells a pending request from the cooldown --------------------

OTHER_TITLE, OTHER_BODY = "Another export", "Export the other items as CSV, one line per item."


def _cli_clock(monkeypatch: pytest.MonkeyPatch, when: float) -> None:
    """The worker commands read the wall clock: pin it to the scenario's time."""
    monkeypatch.setattr(service_commands, "time", SimpleNamespace(time=lambda: when))


def _end_first_request(rig: PlanRig, number: int, how: str) -> None:
    """Withdraw, refuse, supersede or exhaust the waiting request of #number (no planner request is made)."""
    if how == "label-removed":
        rig.tracker.unlabel_as(number, pd.LABEL_PLAN, OPERATOR)
    elif how == "issue-closed":
        rig.tracker.close(number)
    elif how == "superseded":
        rig.request_plan(number)  # removed and re-added: a newer label event
    elif how == "authorization-withdrawn":
        rig.tracker.permissions[OPERATOR] = "read"
        assert at(rig, T0 + 30).ignored  # refused (answered); the operator's permission comes back afterwards
        assert planning_view(rig.store) == []  # at once: the answered request no longer waits
        rig.tracker.permissions[OPERATOR] = "admin"
    at(rig, T0 + 60)


@pytest.mark.parametrize("how", ["label-removed", "issue-closed", "superseded", "authorization-withdrawn",
                                 "budget-exhausted"])
def test_the_cooldown_outlasts_the_request_that_recorded_it(repo: Path, state_dir: Path, how: str) -> None:
    budget = how == "budget-exhausted"
    rig = rig_for(repo, state_dir, limited(None) if budget else limited(), SINGLE,
                  config=recovery(subscription_max_rechecks=1) if budget else None)
    first = rig.issue()
    original = rig.request_plan(first)
    at(rig, T0)
    if budget:  # the second notice exceeds the budget: operator attention, its wait recorded in the same write
        rig.planner.results = [limited(None), SINGLE]
        at(rig, T0 + 900)
        assert rig.plan_record(first).status == "attention"
    else:
        _end_first_request(rig, first, how)
    until = wait_of(rig, first)["until_epoch"]
    assert until == (T0 + 1800 if budget else RESET + 60)
    calls = len(rig.planner.requests)
    second = rig.issue(title=OTHER_TITLE, body=OTHER_BODY)
    rig.request_plan(second)
    for when in (T0 + 1000, until - 1):  # another eligible, authorized request stays blocked until the recorded time
        at(rig, when)
        assert len(rig.planner.requests) == calls and rig.plan_record(second) is None
        assert cooldown(rig.store, when)["until_epoch"] == until  # type: ignore[index]
    rig.coord = rig.make(config=rig.config)  # and across a restart
    assert not at(rig, until - 1).plans and len(rig.planner.requests) == calls
    for when in (until, until + 60, until + 120):  # then it is planned (one planner run per poll)
        at(rig, when)
    assert rig.plan_record(second).status == "published" and cooldown(rig.store, until) is None
    planned_first = rig.plan_record(first).status == "published"
    assert planned_first is (how == "superseded")  # only the NEWER request of #first is ever planned
    if planned_first:
        assert rig.plan_record(first).versions[0]["request"]["id"] != original["id"]


@pytest.mark.parametrize("how", ["label-removed", "issue-closed", "superseded", "authorization-withdrawn"])
def test_an_ended_request_is_reported_as_the_cooldown_not_as_pending(lrig: PlanRig, how: str,
                                                                      capsys: pytest.CaptureFixture[str],
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    _cli_clock(monkeypatch, T0 + 60)
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    _end_first_request(lrig, number, how)
    report = lrig.poll(apply=False)
    assert planning_view(lrig.store) == [] and report.service_state() is None  # no plan request waits
    sub = PlanRecord.from_dict(lrig.store.load_record("plan", feature_id_for(number)))
    wait = (sub.request or {}).get("subscription_wait") or {}
    if how == "authorization-withdrawn":
        assert sub.request["id"] in sub.handled_requests  # answered (refused): no `ended` mark is needed
    else:
        assert wait["ended"] and wait["ended_at"] and not wait["resumed_at"]
        assert ("superseded by the newer label event" in wait["ended"]) is (how == "superseded")
    assert cooldown(lrig.store, T0 + 60)["until_epoch"] == RESET + 60  # type: ignore[index]
    health = health_report(lrig.store, lrig.config, T0 + 60)
    assert health["plans"] == [] and health["planning_cooldown"]["until_epoch"] == RESET + 60
    state = ["--state-dir", str(lrig.state)]
    for command in ("status", "waiting"):
        assert cli_main([*state, "worker", command]) == 0
        out = capsys.readouterr().out
        assert "Planning: WAITING_SUBSCRIPTION" not in out
        assert "Planner subscription cooldown (all Issues; not a plan request)" in out
    assert cli_main([*state, "github", "planning", "status"]) == 0
    out = capsys.readouterr().out
    assert "WAITING_SUBSCRIPTION" not in out and ("withdrawn" in out or how == "authorization-withdrawn")
    if how != "authorization-withdrawn":
        kinds = [e["kind"] for e in lrig.store.events() if e["kind"].startswith("plan-subscription")]
        assert kinds == ["plan-subscription-wait", "plan-subscription-withdrawn"]  # marked once, not every poll


def test_a_pending_request_and_the_cooldown_are_reported_separately(lrig: PlanRig,
                                                                    capsys: pytest.CaptureFixture[str],
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    _cli_clock(monkeypatch, T0 + 60)
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    assert cli_main(["--state-dir", str(lrig.state), "worker", "status"]) == 0
    out = capsys.readouterr().out
    assert "Planning: WAITING_SUBSCRIPTION (pending authorized request" in out
    assert "Planner subscription cooldown (all Issues; not a plan request)" in out
    at(lrig, RESET + 60)  # resumed and published: neither is reported any more
    _cli_clock(monkeypatch, RESET + 60)
    assert planning_view(lrig.store) == [] and cooldown(lrig.store, RESET + 60) is None
    assert cli_main(["--state-dir", str(lrig.state), "worker", "status"]) == 0
    out = capsys.readouterr().out
    assert "WAITING_SUBSCRIPTION" not in out and "Planner subscription cooldown" not in out


def test_a_reopened_issue_s_request_is_pending_again_and_resumes(lrig: PlanRig) -> None:
    number = lrig.issue()
    event = lrig.request_plan(number)
    at(lrig, T0)
    lrig.tracker.close(number)
    at(lrig, T0 + 60)
    assert planning_view(lrig.store) == []
    lrig.tracker.update_issue(number, state="open")  # the same label event is the newest again
    at(lrig, T0 + 120)
    assert [r["category"] for r in planning_view(lrig.store)] == [WAITING_SUBSCRIPTION]
    assert "ended" not in wait_of(lrig, number) and len(lrig.planner.requests) == 1
    assert at(lrig, RESET + 60).plans and lrig.plan_record(number).versions[0]["request"]["id"] == event["id"]


# -- 5. cancellation, invalid plans, failures -------------------------------------------------------------------------

def test_a_cancelled_resumed_run_gives_its_attempt_back_and_plans_later(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(), PlannerResult("cancelled", error="the planner run was cancelled"),
                  SINGLE)
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    report = at(rig, RESET + 60)  # stop / pause cancelled the resumed run (planning_hooks)
    assert "cancelled" in report.deferred[0] and rig.plan_record(number).attempts == 0
    assert at(rig, RESET + 120).plans and len(rig.planner.requests) == 3


def test_pause_and_stop_cancel_a_resumed_run_and_keep_the_request(lrig: PlanRig) -> None:
    """The Worker service's own hooks (autonomy.planning_hooks): a pause or stop cancels the planner; the attempt
    is given back, the request and its label stay, and it is planned once the Worker runs again."""
    number = lrig.issue()
    event = lrig.request_plan(number)
    at(lrig, T0)

    def obeys(request: PlannerRequest) -> PlannerResult:
        if request.cancelled is not None and request.cancelled():
            return PlannerResult("cancelled", error="the planner run was cancelled")
        return PlannerResult("ok", proposal=SINGLE)
    lrig.planner.results = [obeys]
    for control in ({"pause": True, "pause_reason": "test"}, {"pause": False, "stop": "test"}):
        write_control(lrig.store, **control)
        hooks = planning_hooks(lrig.store, lambda: None)
        assert hooks["cancelled"]() is True
        report = IntakePoller(lrig.coord, planner=lrig.planner, clock=lambda: RESET + 60, **hooks).poll(apply=True)
        record = lrig.plan_record(number)
        assert "cancelled" in report.deferred[0] and not report.plans
        assert (record.status, record.attempts, record.request["id"]) == ("planning", 0, event["id"])
        assert pd.LABEL_PLAN in lrig.labels(number) and not lrig.plan_comments(number)
    write_control(lrig.store, stop=None)
    hooks = planning_hooks(lrig.store, lambda: None)
    assert IntakePoller(lrig.coord, planner=lrig.planner, clock=lambda: RESET + 120, **hooks).poll(apply=True).plans
    assert len(lrig.plan_comments(number)) == 1


# -- 5b. the binding lasts as long as the request: after a cancelled, unavailable or interrupted resumed run ----------

CANCELLED = PlannerResult("cancelled", error="the planner run was cancelled")
UNAVAILABLE = PlannerResult("unavailable", error="Claude Code is not available")
NEW_BODY = "A different specification: export everything as JSON instead."


def _interrupted_resume(rig: PlanRig, number: int, outcome: PlannerResult) -> None:
    """Exhaustion at T0, then the resumed run after the reset ends `outcome` (its attempt given back)."""
    rig.request_plan(number)
    at(rig, T0)
    rig.planner.results = [outcome, SINGLE]
    report = at(rig, RESET + 60)
    record = rig.plan_record(number)
    assert outcome.status in report.deferred[0] and (record.status, record.attempts) == ("planning", 0)
    assert wait_of(rig, number)["resumed_at"] and cooldown(rig.store, RESET + 60) is None


@pytest.mark.parametrize("outcome", [CANCELLED, UNAVAILABLE], ids=["cancelled", "unavailable"])
def test_a_changed_spec_after_an_interrupted_resume_is_never_planned(lrig: PlanRig, outcome: PlannerResult) -> None:
    number = lrig.issue()
    _interrupted_resume(lrig, number, outcome)
    outside(lrig, number, body=NEW_BODY)
    report = at(lrig, RESET + 120)
    record = lrig.plan_record(number)
    assert len(lrig.planner.requests) == 2 and report.rejected and not lrig.plan_comments(number)
    assert record.status == "attention" and "changed while the plan request waited" in record.attention["reason"]
    at(lrig, RESET + 3600)
    assert len(lrig.planner.requests) == 2 and len(attention_notices(lrig, number)) == 1


def test_a_changed_model_after_a_cancelled_resume_is_never_substituted(lrig: PlanRig) -> None:
    number = lrig.issue()
    _interrupted_resume(lrig, number, CANCELLED)
    lrig.coord = lrig.make(config=recovery(model="sonnet"))
    at(lrig, RESET + 120)
    record = lrig.plan_record(number)
    assert record.status == "attention" and "provider or model changed" in record.attention["reason"]
    assert len(lrig.planner.requests) == 2 and not lrig.plan_comments(number)


def _died(_request: PlannerRequest) -> PlannerResult:
    raise SimulatedCrash("the Worker died while the resumed planner ran")


@pytest.mark.parametrize("interruption", ["cancelled", "worker-died"])
def test_the_binding_survives_a_restart_after_the_resume(repo: Path, state_dir: Path, interruption: str) -> None:
    """A restart after a cancelled resumed run, or after a resumed run the Worker died in (its attempt stays counted;
    the ordinary budget of 2 still allows another run): the original binding is enforced either way."""
    rig = rig_for(repo, state_dir, limited(), config=recovery(max_attempts=2))
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    if interruption == "cancelled":
        rig.planner.results = [CANCELLED, SINGLE]
        at(rig, RESET + 60)
    else:
        rig.planner.results = [_died, SINGLE]
        with pytest.raises(SimulatedCrash):
            at(rig, RESET + 60)
        assert rig.plan_record(number).attempts == 1  # write-ahead: one of the two ordinary attempts is used
    rig.coord = rig.make(config=rig.config)  # the restarted Worker
    outside(rig, number, body=NEW_BODY)
    at(rig, RESET + 120)
    record = rig.plan_record(number)
    assert record.status == "attention" and "changed while the plan request waited" in record.attention["reason"]
    assert len(rig.planner.requests) == 2 and not rig.plan_comments(number)


def test_a_cancelled_resume_without_changes_publishes_exactly_one_plan(lrig: PlanRig) -> None:
    number = lrig.issue()
    event = lrig.request_plan(number)
    at(lrig, T0)
    lrig.planner.results = [CANCELLED, CANCELLED, SINGLE]
    at(lrig, RESET + 60)
    lrig.coord = lrig.make(config=lrig.config)  # a restart in between changes nothing
    at(lrig, RESET + 120)
    assert at(lrig, RESET + 180).plans
    record = lrig.plan_record(number)
    assert (record.status, record.attention, record.versions[0]["request"]["id"]) == ("published", None, event["id"])
    for later in (RESET + 240, RESET + 3600):
        at(lrig, later)
    assert len(lrig.plan_comments(number)) == 1 and len(lrig.planner.requests) == 4


def test_repeated_limits_after_a_cancelled_resume_keep_the_original_budget(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(None), config=recovery(subscription_max_rechecks=2))
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    rig.planner.results = [CANCELLED, limited(None)]
    at(rig, T0 + 900)  # resumed, cancelled: the expired cooldown is NOT renewed — the next poll runs the planner
    assert cooldown(rig.store, T0 + 960) is None
    at(rig, T0 + 960)
    wait = wait_of(rig, number)
    assert (wait["notices"], wait["since_epoch"], wait["resumed_at"]) == (2, T0, None)  # the budget goes on
    at(rig, wait["until_epoch"])  # the third notice exceeds `subscription_max_rechecks: 2`
    record = rig.plan_record(number)
    assert record.status == "attention" and "still exhausted after 2 recheck(s)" in record.attention["reason"]
    assert len(rig.planner.requests) == 4


def test_a_new_label_event_after_an_interrupted_resume_plans_the_new_text(lrig: PlanRig) -> None:
    number = lrig.issue()
    _interrupted_resume(lrig, number, CANCELLED)
    old = lrig.plan_record(number).request["id"]
    outside(lrig, number, body=NEW_BODY)
    new = lrig.request_plan(number)  # the operator asks again for the CURRENT text: a new request and binding
    assert at(lrig, RESET + 120).plans
    record = lrig.plan_record(number)
    remote = lrig.remote(number)
    assert record.request["id"] == new["id"] != old and record.versions[0]["request"]["id"] == new["id"]
    assert record.versions[0]["spec_sha256"] == pd.spec_sha256(remote.title, remote.body)
    assert record.status == "published" and len(lrig.plan_comments(number)) == 1


def test_invalid_plans_after_the_resume_use_the_ordinary_attempts(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, limited(), INVALID, INVALID)
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    at(rig, RESET + 60)
    record = rig.plan_record(number)
    assert record.status == "attention" and "kind" not in record.attention and "refused" in record.attention["reason"]
    assert len(rig.planner.requests) == 3


def test_an_unavailable_planner_is_not_a_subscription_wait(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, PlannerResult("unavailable", error="Claude Code is using API-key authentication"),
                  SINGLE)
    number = rig.issue()
    rig.request_plan(number)
    report = at(rig, T0)
    assert not report.ok and not wait_of(rig, number) and cooldown(rig.store, T0) is None
    assert at(rig, T0 + 60).plans


# -- 6. crash consistency (deterministic fault injection) ------------------------------------------------------------

def test_a_crash_after_the_wait_is_recorded_keeps_waiting(lrig: PlanRig) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    with pytest.raises(SimulatedCrash):
        at(lrig, T0, faults=(f"crash-after-plan-subscription-recorded:{number}",))
    lrig.coord = lrig.make()
    record = lrig.plan_record(number)
    assert record.attempts == 0 and wait_of(lrig, number)["until_epoch"] == RESET + 60
    at(lrig, T0 + 60)
    assert len(lrig.planner.requests) == 1
    assert at(lrig, RESET + 60).plans and len(lrig.plan_comments(number)) == 1


@pytest.mark.parametrize("fault", ["crash-after-plan-subscription-recorded", "crash-after-plan-attention-notice"])
def test_an_exhausted_budget_stays_exhausted_after_a_crash(repo: Path, state_dir: Path, fault: str) -> None:
    rig = rig_for(repo, state_dir, limited(None), config=recovery(subscription_max_rechecks=1))
    number = rig.issue()
    event = rig.request_plan(number)
    at(rig, T0)
    with pytest.raises(SimulatedCrash):  # still exhausted at the last recheck: attention, then the crash
        at(rig, T0 + 900, faults=(f"{fault}:{number}",))
    record = rig.plan_record(number)
    assert record.status == "attention" and event["id"] in record.handled_requests and record.attempts == 0
    rig.coord = rig.make()
    for later in (T0 + 1800, T0 + 7200):  # restarted: the notice and the label cleanup complete, nothing is asked
        at(rig, later)
    assert len(rig.planner.requests) == 2 and len(attention_notices(rig, number)) == 1
    assert pd.LABEL_PLAN not in rig.labels(number)


def test_a_crash_after_an_ordinary_attention_still_posts_its_notice(repo: Path, state_dir: Path) -> None:
    rig = rig_for(repo, state_dir, INVALID, config=planning_config())
    number = rig.issue()
    rig.request_plan(number)
    with pytest.raises(SimulatedCrash):  # the pre-existing window: recorded, the notice not posted yet
        at(rig, T0, faults=(f"crash-after-plan-attention-recorded:{number}",))
    rig.coord = rig.make()
    at(rig, T0 + 60)
    at(rig, T0 + 120)
    assert len(attention_notices(rig, number)) == 1 and pd.LABEL_PLAN not in rig.labels(number)
    assert len(rig.planner.requests) == 2


@pytest.mark.parametrize("fault", ["crash-after-plan-recorded", "crash-after-plan-comment"])
def test_a_crash_while_publishing_the_resumed_plan_publishes_exactly_one(lrig: PlanRig, fault: str) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    with pytest.raises(SimulatedCrash):
        at(lrig, RESET + 60, faults=(f"{fault}:{number}",))
    lrig.coord = lrig.make()
    at(lrig, RESET + 120)
    record = lrig.plan_record(number)
    assert record.status == "published" and [v["version"] for v in record.versions] == [1]
    assert len(lrig.plan_comments(number)) == 1 and len(lrig.planner.requests) == 2


# -- 7. reporting, dry runs, compatibility ----------------------------------------------------------------------------

def test_a_dry_run_during_the_cooldown_is_read_only(lrig: PlanRig) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    before = (json.dumps(lrig.plan_record(number).to_dict(), sort_keys=True), len(lrig.store.events()),
              len(lrig.tracker.list_comments(number)), sorted(lrig.labels(number)))
    report = at(lrig, T0 + 60, apply=False)
    assert any("no planner request before" in w for w in report.waiting) and not report.writes
    assert before == (json.dumps(lrig.plan_record(number).to_dict(), sort_keys=True), len(lrig.store.events()),
                      len(lrig.tracker.list_comments(number)), sorted(lrig.labels(number)))
    outside(lrig, number, body="A different specification: export everything as JSON instead.")
    comments = len(lrig.tracker.list_comments(number))
    report = at(lrig, T0 + 120, apply=False)  # a broken binding is reported, not acted on
    assert report.rejected and "changed while the plan request waited" in report.rejected[0]["reason"]
    assert before[:2] == (json.dumps(lrig.plan_record(number).to_dict(), sort_keys=True), len(lrig.store.events()))
    assert len(lrig.tracker.list_comments(number)) == comments and pd.LABEL_PLAN in lrig.labels(number)
    assert len(lrig.planner.requests) == 1


def test_worker_and_planning_commands_report_the_wait(lrig: PlanRig, capsys: pytest.CaptureFixture[str]) -> None:
    number = lrig.issue()
    lrig.request_plan(number)
    at(lrig, T0)
    rows = planning_view(lrig.store)
    assert [(r["issue"], r["category"]) for r in rows] == [(number, WAITING_SUBSCRIPTION)]
    assert idle_state({"publish": None, "intake": lrig.poll(apply=False).service_state()})[0] == "WAITING"
    service = new_service_record()  # a live, responsive service (this process stands in for it)
    service.identity, service.state, service.heartbeat_at = ProcessIdentity.current().to_dict(), "WAITING", \
        iso(time.time())
    with lrig.store.transaction():
        lrig.store.save_record("service", service)
    health = health_report(lrig.store, lrig.config, time.time())
    assert health["healthy"] is True and health["plans"][0]["category"] == WAITING_SUBSCRIPTION
    state = ["--state-dir", str(lrig.state)]
    assert cli_main([*state, "worker", "status"]) == 0
    out = capsys.readouterr().out
    assert f"{feature_id_for(number)}:" in out and "Planning: WAITING_SUBSCRIPTION" in out
    assert f"Resume after: {iso(RESET + 60)}" in out and "Planner attempts consumed: 0" in out
    assert "Provider: claude (Claude Code)" in out and "Model: opus" in out
    assert cli_main([*state, "worker", "waiting"]) == 0
    assert "Planning: WAITING_SUBSCRIPTION" in capsys.readouterr().out
    assert cli_main([*state, "worker", "attention"]) == 0
    assert "nothing needs attention" in capsys.readouterr().out
    assert cli_main([*state, "github", "planning", "status"]) == 0
    assert "subscription: WAITING_SUBSCRIPTION" in capsys.readouterr().out
    assert cli_main([*state, "github", "planning", "show", str(number), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["request"]["subscription_wait"]["until"] == iso(RESET + 60)


def test_exhaustion_is_visible_as_operator_attention(repo: Path, state_dir: Path,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    rig = rig_for(repo, state_dir, limited(None), config=recovery(subscription_max_rechecks=1))
    number = rig.issue()
    rig.request_plan(number)
    at(rig, T0)
    at(rig, T0 + 900)
    assert [r["category"] for r in planning_view(rig.store)] == [SUBSCRIPTION_ATTENTION]
    service = new_service_record()
    service.identity, service.state, service.heartbeat_at = ProcessIdentity.current().to_dict(), "WAITING", \
        iso(time.time())
    with rig.store.transaction():
        rig.store.save_record("service", service)
    assert health_report(rig.store, rig.config, time.time())["healthy"] is False
    assert cli_main(["--state-dir", str(rig.state), "worker", "attention"]) == 1
    out = capsys.readouterr().out
    assert "SUBSCRIPTION_EXHAUSTED" in out and "re-add `worker:plan`" in out


def test_records_and_configurations_of_the_previous_version_still_load(prig: PlanRig) -> None:
    number = prig.issue()
    prig.published(number)
    raw = prig.plan_record(number).to_dict()  # no subscription_wait anywhere: the previous version's record
    assert PlanRecord.from_dict(raw).request is not None and not planning_view(prig.store)
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    planning = data["github"]["planning"]
    assert (planning["subscription_recovery"], planning["subscription_max_rechecks"],
            planning["subscription_max_wait_seconds"]) == (False, 36, 604800)
    for key in ("subscription_recovery", "subscription_max_rechecks", "subscription_max_wait_seconds"):
        del planning[key]
    loaded = config_from_mapping(data).github.planning
    assert (loaded.subscription_recovery, loaded.subscription_max_rechecks) == (False, 36)
    assert default_config().github.planning.subscription_recovery is False


@pytest.mark.parametrize(("change", "message"), [
    ({"subscription_max_rechecks": 0}, "subscription_max_rechecks must be 1..200"),
    ({"subscription_max_rechecks": 201}, "subscription_max_rechecks must be 1..200"),
    ({"subscription_max_wait_seconds": 100}, "subscription_max_wait_seconds must be 3600..691200"),
    ({"subscription_recovery": "yes"}, "subscription_recovery must be true or false"),
])
def test_the_recovery_configuration_is_validated(change: dict[str, Any], message: str) -> None:
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    data["github"]["planning"].update(change)
    with pytest.raises(ConfigError, match=message):
        config_from_mapping(data)
