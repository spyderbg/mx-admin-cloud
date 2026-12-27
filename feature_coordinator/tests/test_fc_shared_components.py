"""Issue #104 (B4): the Feature Planner and the AI Review under the shared subscription availability, beside Task
Execution (B3) — one state directory, one subscription record, every component's REAL launch path.

The REAL ClaudeCodePlanner and ClaudeCodeReviewer run with a scripted Claude Code (their login check and their CLI are
fakes: the verified account's identity, one recorded stream per model request — PR #97's limit envelope, a valid plan,
a structured review answer); tasks run the REAL native runner on the fake `claude` CLI; the Worker's reviewer runs as a
real OS process (fc_fake_reviewer_process.py) that keeps ClaudeCodeReviewer's Gate contract. The mock tracker is
GitHub. One simulated clock drives every component. No model, no subscription use.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from feature_coordinator import component_availability, review_worker, task_availability
from feature_coordinator import plan_digest as pd
from feature_coordinator.component_availability import DEFERRAL_DETAIL, covered, gate_for, precheck, reconcile
from feature_coordinator.errors import LockBusyError, StateDirError
from feature_coordinator.intake import feature_id_for
from feature_coordinator.intake_poll import IntakePoller
from feature_coordinator.issues import MockIssueTracker
from feature_coordinator.model import FeatureState, TaskState
from feature_coordinator.native_backend import NativeCliRunner, SubscriptionCheck
from feature_coordinator.planner import ClaudeCodePlanner, PlannerRequest
from feature_coordinator.planning import load_plan
from feature_coordinator.review import ReviewRecord, ReviewRunner, load_review
from feature_coordinator.review_process import REVIEW_TAG_ENV, run_exec
from feature_coordinator.review_worker import ReviewStep
from feature_coordinator.reviewer import ClaudeCodeReviewer, ReviewRequest, ReviewResult
from feature_coordinator.store import StateStore
from feature_coordinator.subscription_availability import (
    AVAILABLE, COOLING, PROBE_DUE, PROBING, observation, observation_id,
)
from feature_coordinator.subscription_ledger import clear, load, observe, probe_status
from feature_coordinator.subscription_limit import SubscriptionLimit
from feature_coordinator.subscription_report import shared_view
from feature_coordinator.subscription_runs import ADMITTED_EVENT, SETTLED_EVENT, run_limit
from feature_coordinator.subscription_scope import account_identity, directory
from feature_coordinator.supervisor import RUN_TAG_ENV, Supervision
from feature_coordinator.task_availability import DEFERRED_EVENT, SubscriptionDeferredError, settled_hook
from feature_coordinator.workflow import FeatureSpec, TaskSpec

from fc_helpers import config_with_agents
from test_fc_autonomy import T0
from test_fc_intake import OPERATOR
from test_fc_issue_planning import SINGLE
from test_fc_planning_subscription import INVALID
from test_fc_publish import PubRig, draft_open, github_origin, remote  # pylint: disable=unused-import
from test_fc_review import FakeReviewer, finding, review_config, structured_answer
from test_fc_review_worker import Launcher, github_requests
from test_fc_reviewer import PROBE, delivery
from test_fc_subscription_recovery import pr97_events
from test_fc_task_shared_availability import (  # pylint: disable=unused-import
    ACCOUNT_B, API_WRITE, DEFAULT_ACCOUNT, LIMIT, agent, scope_of, sessions, state, steer,
)

INIT = {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "apiKeySource": "none"}
PLAN_OK = [INIT, {"type": "result", "subtype": "success", "is_error": False, "result": "", "structured_output": SINGLE}]
PLAN_REFUSED = [INIT, {"type": "result", "subtype": "success", "is_error": False, "result": "",
                       "structured_output": INVALID}]
LIMIT_RESET = T0 + 3600


def identity(account: dict[str, Any] | None = None) -> str:
    found = account_identity({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                              **DEFAULT_ACCOUNT, **(account or {})})
    assert found
    return found


def limited(reset: float = LIMIT_RESET) -> list[dict[str, Any]]:
    """PR #97's recorded envelope, its reset moved onto the simulated clock."""
    return json.loads(json.dumps(pr97_events()).replace("1795942200", str(int(reset))))


def head_in(prompt: str) -> str:
    match = re.search(r"Reviewed head: ([0-9a-f]{40})", prompt)
    assert match is not None
    return match.group(1)


def answer(verdict: str = "pass", *findings: dict[str, Any]) -> Callable[[str], str]:  # pylint: disable=keyword-arg-before-vararg
    return lambda prompt: delivery(structured_answer(head_in(prompt), verdict, findings=list(findings)))


class Now:  # pylint: disable=too-few-public-methods
    """The simulated clock every component of a test shares."""

    def __init__(self, at: float = T0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


class Login:  # pylint: disable=too-few-public-methods
    """The planner's and the reviewer's login check: the verified account (or none) of a check made NOW."""

    def __init__(self) -> None:
        self.account: dict[str, Any] | None = None
        self.verified = True

    def __call__(self, *_args: Any, **_kwargs: Any) -> SubscriptionCheck:
        return SubscriptionCheck(True, "claude.ai subscription (max)",
                                 identity=identity(self.account) if self.verified else "")


class CLI:
    """Claude Code behind the real planner or reviewer: one scripted session per model request (a stream, a callable
    of the prompt returning one, or `timeout` / `cancelled`)."""

    def __init__(self, *sessions: Any) -> None:
        self.sessions = list(sessions)
        self.envs: list[dict[str, str]] = []
        self.clock: Callable[[], float] | None = None  # the output is written at this (simulated) time

    @property
    def requests(self) -> int:
        return len(self.envs)

    def __call__(self, _argv: Any, *, env: dict[str, str], stdout_path: Path, stdin_path: Path,
                 **_kwargs: Any) -> Supervision:
        self.envs.append(dict(env))
        session = self.sessions.pop(0)
        if callable(session):
            session = session(stdin_path.read_text(encoding="utf-8"))
        if session in ("timeout", "cancelled"):
            return Supervision(session, -15, 600.0, 4242)
        text = session if isinstance(session, str) else "".join(json.dumps(e) + "\n" for e in session)
        stdout_path.write_text(text, encoding="utf-8")
        if self.clock is not None:
            os.utime(stdout_path, (self.clock(), self.clock()))
        return Supervision("exited", 1 if '"is_error": true' in text else 0, 0.5, 4242)


def b4_config(agent_path: Path, *, shared: bool = True, **review: Any) -> Any:
    config = review_config()
    github = config.github
    config = dataclasses.replace(
        config, worker=dataclasses.replace(config.worker, subscription_shared=shared),
        github=dataclasses.replace(
            github, planning=dataclasses.replace(github.planning, enabled=True, subscription_recovery=True),
            review=dataclasses.replace(github.review, **{"subscription_recovery": True, **review})))
    return config_with_agents(config, agent_path)


class B4Rig:  # pylint: disable=too-many-instance-attributes
    """One coordinator: an approved Issue's Draft PR for the AI review, plan requests on further Issues, a native
    Claude Code task of another feature — all on one state directory and one simulated clock. A checkout has one
    active feature: the rig parks the other one (`blocked`, a test-only state write) while one of them is used."""

    def __init__(self, repo: Path, state_dir: Path, origin: Path, agent_path: Path, monkeypatch: pytest.MonkeyPatch,
                 config: Any = None) -> None:
        self.now = Now()
        for module in (task_availability, component_availability):
            monkeypatch.setattr(module, "CLOCK", self.now)
        task_availability.forget_identities()
        component_availability.forget_identities()
        self.agent, self.login = agent_path, Login()
        self.config = config or b4_config(agent_path)
        self.pub = PubRig(repo, state_dir, origin, config=self.config)
        self.number, self.feature, self.pr, self.task_id = 0, "", 0, ""

    @property
    def coord(self) -> Any:
        return self.pub.coord

    @property
    def store(self) -> StateStore:
        return self.pub.store

    def scope(self, account: dict[str, Any] | None = None) -> str:
        return scope_of(self.store, account)

    def state(self, account: dict[str, Any] | None = None) -> str:
        return state(self.store, self.scope(account), self.now())

    def planner(self, cli: CLI) -> ClaudeCodePlanner:
        cli.clock = self.now
        return ClaudeCodePlanner(self.config, probe=lambda _p: PROBE, auth_check=self.login, run=cli, clock=self.now,
                                 environ={"PATH": "/usr/bin", "HOME": "/home/op"})

    def reviewer(self, cli: CLI) -> ClaudeCodeReviewer:
        cli.clock = self.now
        return ClaudeCodeReviewer(self.config, probe=lambda _p: PROBE, auth_check=self.login, run=cli, clock=self.now,
                                  environ={"PATH": "/usr/bin", "HOME": "/home/op"})

    def request_plan(self, number: int | None = None) -> int:
        number = number or self.pub.issue(title="Export the categories", body="Add a CSV export command.")
        self.pub.tracker.label_as(number, pd.LABEL_PLAN, OPERATOR)
        return number

    def plan(self, cli: CLI) -> Any:
        return IntakePoller(self.coord, planner=self.planner(cli), clock=self.now).poll(apply=True)

    def _park(self, feature_id: str, state_now: FeatureState) -> None:
        if feature_id:
            with self.store.transaction():
                feature = self.store.load_feature(feature_id)
                feature.state = state_now
                self.store.save_feature(feature)

    def ensure_pr(self) -> None:
        """The AI review's Draft PR (its feature in review; a task feature parked)."""
        if self.task_id:
            self._park("w4", FeatureState.BLOCKED)
        if self.feature:
            self._park(self.feature, FeatureState.REVIEW)
        else:
            self.number, _task, self.feature, self.pr = draft_open(self.pub)

    def review(self, cli: CLI, **kwargs: Any) -> Any:
        self.ensure_pr()
        return ReviewRunner(self.coord, reviewer=self.reviewer(cli), clock=self.now).run(self.feature, apply=True,
                                                                                         **kwargs)

    def entry(self) -> dict[str, Any]:
        record = load_review(self.store, self.feature)
        assert record is not None
        found = record.entry(record.current)
        assert found is not None
        return found

    def run_task(self, *sessions: list, account: dict[str, Any] | None = None) -> Any:
        self._park(self.feature, FeatureState.BLOCKED)
        if not self.task_id:
            self.coord.runners["backend"] = NativeCliRunner(self.config.provider_for("backend"), self.config)  # type: ignore[arg-type]
            self.coord.activate(self.coord.plan(FeatureSpec("w4", "W4", (TaskSpec("api", "backend", "API"),))).id)
            self.task_id = "w4.api"
        else:
            self._park("w4", FeatureState.ACTIVE)
        steer(self.agent, *sessions, account=account)
        task_availability.forget_identities()
        return self.coord.run_task(self.task_id)

    def plan_record(self, number: int) -> Any:
        return load_plan(self.store, feature_id_for(number))

    def labels(self, number: int) -> set[str]:
        return set(self.pub.remote(number).labels)

    def own_comments(self, number: int) -> list[str]:
        return [c.body for c in self.pub.tracker.list_comments(number) if c.author == self.pub.tracker.viewer]

    def kinds(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.store.events() if e["kind"] == kind]


@pytest.fixture
def b4(repo: Path, state_dir: Path, github_origin: Path, agent: Path, monkeypatch: pytest.MonkeyPatch) -> B4Rig:
    return B4Rig(repo, state_dir, github_origin, agent, monkeypatch)


# -- the three components' limits, through their real paths -----------------------------------------------------------

def task_limit(b4: B4Rig) -> None:
    run = b4.run_task(LIMIT)
    assert run.runner.status == "failed" and sessions(b4.agent) == 1
    [mark] = [e for e in b4.kinds(SETTLED_EVENT) if e["holder"].startswith("task:")]
    assert (mark["outcome"], mark["recorded_by"]) == ("limit", "run")  # the launch recorded its run itself


def planning_limit(b4: B4Rig) -> None:
    cli = CLI(limited())
    number = b4.request_plan()
    b4.plan(cli)
    assert cli.requests == 1 and (b4.plan_record(number).request or {}).get("subscription_wait")


def review_limit(b4: B4Rig) -> None:
    cli = CLI(limited())
    b4.review(cli)
    assert cli.requests == 1 and b4.entry()["subscription_wait"]


def task_deferred(b4: B4Rig) -> None:
    before = sessions(b4.agent)
    with pytest.raises(SubscriptionDeferredError, match="no model request was made"):
        b4.run_task(API_WRITE)
    assert sessions(b4.agent) == before and b4.store.load_task(b4.task_id).state is TaskState.READY


def planning_deferred(b4: B4Rig) -> None:
    cli = CLI(PLAN_OK)
    number = b4.request_plan()
    b4.plan(cli)
    assert cli.requests == 0 and b4.plan_record(number) is None       # before anything is counted or written
    assert pd.LABEL_PLAN in b4.labels(number)                          # the request stays pending, unanswered


def review_deferred(b4: B4Rig) -> None:
    cli = CLI(answer())
    b4.ensure_pr()
    record = load_review(b4.store, b4.feature)
    attempts = record.entry(record.current)["attempts"] if record and record.current else 0
    report = b4.review(cli)
    assert cli.requests == 0 and b4.entry()["attempts"] == attempts and report.status == "waiting-subscription"


LIMITS = {"task": task_limit, "planning": planning_limit, "review": review_limit}
DEFERRALS = {"task": task_deferred, "planning": planning_deferred, "review": review_deferred}


# -- 1. the six propagation directions --------------------------------------------------------------------------------

@pytest.mark.parametrize(("source", "target"), [
    ("task", "planning"), ("task", "review"), ("planning", "task"), ("planning", "review"), ("review", "task"),
    ("review", "planning")])
def test_a_trusted_limit_of_one_component_holds_back_the_others(b4: B4Rig, source: str, target: str) -> None:
    LIMITS[source](b4)
    [obs] = load(b4.store).scopes[b4.scope()]["observations"]
    assert obs["component"] == source and obs["recorded_by"] in ("run", "launch") and b4.state() == COOLING
    b4.now.at += 60
    DEFERRALS[target](b4)
    assert b4.state() == COOLING                                       # a deferral never changes the record
    deferred = b4.kinds(DEFERRED_EVENT)
    assert not deferred or all(e["holder"].startswith("task:") for e in deferred)  # nothing reached a launch boundary


def test_distinct_accounts_and_unrelated_providers_stay_unaffected(b4: B4Rig) -> None:
    task_limit(b4)                                                     # account A is exhausted (a task's limit)
    b4.login.account = ACCOUNT_B                                       # the reviewer and the planner log in as B
    cli = CLI(answer())
    b4.review(cli)
    assert cli.requests == 1 and b4.entry()["outcome"] == "PASS"
    number = b4.request_plan()
    planned = CLI(PLAN_OK)
    b4.plan(planned)
    assert planned.requests == 1 and b4.plan_record(number).status == "published"
    assert b4.state() == COOLING and b4.state(ACCOUNT_B) == AVAILABLE  # B's successes never touch A's cooldown
    assert not [e for e in b4.kinds(DEFERRED_EVENT) if e.get("component")]


def test_component_local_cooldowns_stay_active_and_independent(b4: B4Rig) -> None:
    planning_limit(b4)
    clear(b4.store, b4.scope(), actor="operator", reason="test: the shared cooldown is lifted", now=b4.now(),
          apply=True)
    assert b4.state() == AVAILABLE
    b4.now.at += 60
    cli = CLI(answer())
    b4.review(cli)                                                     # the review has no local cooldown of its own
    assert cli.requests == 1 and b4.entry()["outcome"] == "PASS"
    second = CLI(PLAN_OK)
    number = b4.request_plan()
    b4.plan(second)
    assert second.requests == 0 and b4.plan_record(number) is None  # planning's own cooldown still holds


# -- 2. budgets: before and after the launch boundary, local deadlines -------------------------------------------------

def test_a_late_planning_deferral_gives_the_attempt_back_and_keeps_its_wait(b4: B4Rig) -> None:
    number = b4.request_plan()
    b4.plan(CLI(limited(T0 + 600)))                                    # the request waits until T0 + 660 (local)
    clear(b4.store, b4.scope(), actor="operator", reason="test", now=b4.now(), apply=True)
    b4.now.at = T0 + 700
    component_availability.forget_identities()
    b4.login.account = ACCOUNT_B                                       # the preliminary identity: account B …
    assert precheck(b4.store, b4.config, "planning", lambda: b4.planner(CLI()), b4.now()) is None
    b4.login.account = None                                            # … the run's own login: account A, cooling
    observe(b4.store, b4.scope(), observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", T0 + 4000, "cli-epoch", ("x",)), b4.now(),
        interval_seconds=900, obs_id=observation_id("task", "elsewhere", "1"), component="task", subject="t",
        recorded_by="test"), now=b4.now())
    cli = CLI(PLAN_OK)
    b4.plan(cli)
    record = b4.plan_record(number)
    wait = (record.request or {})["subscription_wait"]
    assert cli.requests == 0 and record.attempts == 0 and wait["resumed_at"] is None  # still the same waiting request
    [deferred] = [e for e in b4.kinds(DEFERRED_EVENT) if e.get("component") == "planning"]
    assert deferred["scope"] == b4.scope() and "no model request was made" in json.dumps(b4.kinds("plan-deferred"))
    assert deferred["holder"] not in {e["holder"] for e in b4.kinds(ADMITTED_EVENT)}  # never bound: nothing ran


def test_a_late_review_deferral_gives_the_attempt_back_and_keeps_its_wait(b4: B4Rig) -> None:
    b4.review(CLI(limited(T0 + 600)))
    clear(b4.store, b4.scope(), actor="operator", reason="test", now=b4.now(), apply=True)
    b4.now.at = T0 + 700
    component_availability.forget_identities()
    b4.login.account = ACCOUNT_B                                       # the preliminary identity: account B …
    assert precheck(b4.store, b4.config, "review", lambda: b4.reviewer(CLI()), b4.now()) is None
    b4.login.account = None
    observe(b4.store, b4.scope(), observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", T0 + 4000, "cli-epoch", ("x",)), b4.now(),
        interval_seconds=900, obs_id=observation_id("task", "elsewhere", "2"), component="task", subject="t",
        recorded_by="test"), now=b4.now())
    cli = CLI(answer())
    b4.review(cli)
    entry = b4.entry()
    assert cli.requests == 0 and entry["attempts"] == 0 and entry["subscription_wait"]["resumed_at"] is None
    assert entry["attempt_log"][-1]["status"] == "shared-deferral" and not entry["unavailable_since"]


def extend(b4: B4Rig, until: float, name: str = "1") -> None:
    """Another component's newer limit (its own trusted write), in force until *until*."""
    observe(b4.store, b4.scope(), observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", until - 60, "cli-epoch", ("x",)), b4.now(),
        interval_seconds=900, obs_id=observation_id("task", "elsewhere", name), component="task", subject="t",
        recorded_by="test"), now=b4.now())


def extend_at(b4: B4Rig, now: float) -> None:
    """A task's limit (its own trusted write) at the real time *now*, for an hour."""
    observe(b4.store, b4.scope(), observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", now + 3600, "cli-epoch", ("x",)), now,
        interval_seconds=900, obs_id=observation_id("task", "elsewhere", "real"), component="task", subject="t",
        recorded_by="test"), now=now)


def short_wait(b4: B4Rig, seconds: int) -> None:
    github = b4.config.github
    b4.config = dataclasses.replace(b4.config, github=dataclasses.replace(
        github, planning=dataclasses.replace(github.planning, subscription_max_wait_seconds=seconds),
        review=dataclasses.replace(github.review, subscription_max_wait_seconds=seconds)))
    b4.pub.config = b4.config
    b4.pub.coord = b4.pub.make()


def test_a_shared_cooldown_past_the_planning_wait_ends_in_attention_without_a_planner_run(b4: B4Rig) -> None:
    short_wait(b4, 3600)
    number = b4.request_plan()
    b4.plan(CLI(limited(T0 + 600)))                                    # local wait T0 … T0 + 660, at most T0 + 3600
    extend(b4, T0 + 7260)                                              # a task's newer limit (shared)
    b4.now.at = T0 + 3000
    cli = CLI(PLAN_OK)
    b4.plan(cli)
    assert cli.requests == 0 and b4.plan_record(number).status == "planning"  # still within its own wait
    b4.now.at = T0 + 3601
    b4.plan(cli)
    record = b4.plan_record(number)
    assert cli.requests == 0 and record.status == "attention" and record.attention["kind"] == "subscription"
    assert "own wait ended" in record.attention["reason"] and pd.LABEL_PLAN not in b4.labels(number)
    assert any("Plan needs an operator" in c for c in b4.own_comments(number))


def test_a_shared_cooldown_past_the_review_wait_is_error_without_a_reviewer_run(b4: B4Rig) -> None:
    short_wait(b4, 3600)
    b4.review(CLI(limited(T0 + 600)))
    extend(b4, T0 + 7260)
    b4.now.at = T0 + 3000
    review_deferred(b4)                                                # still within its own wait
    b4.now.at = T0 + 3601
    cli = CLI(answer())
    b4.review(cli)
    entry = b4.entry()
    assert cli.requests == 0 and entry["status"] == "complete" and entry["outcome"] == "ERROR"
    assert "own wait ended" in entry["reason"]
    assert any("Independent AI review: ERROR" in c.body for c in b4.pub.tracker.list_comments(b4.pr))


# -- 3. request binding and authorization ------------------------------------------------------------------------------

def test_a_withdrawn_or_changed_plan_request_never_launches_after_the_cooldown(b4: B4Rig) -> None:
    waiting = b4.request_plan()
    b4.plan(CLI(limited(T0 + 300)))                                    # a local wait binds this request's spec
    withdrawn = b4.request_plan()
    b4.plan(CLI())                                                     # held back by the shared cooldown
    assert b4.plan_record(withdrawn) is None
    b4.pub.tracker.unlabel_as(withdrawn, pd.LABEL_PLAN, OPERATOR)      # withdrawn while it waited
    MockIssueTracker(b4.pub.state / "tracker.json").tamper(waiting, body="A different request.")
    clear(b4.store, b4.scope(), actor="operator", reason="test", now=b4.now(), apply=True)
    b4.now.at = T0 + 400
    cli = CLI()
    b4.plan(cli)
    assert cli.requests == 0 and b4.plan_record(withdrawn) is None
    record = b4.plan_record(waiting)
    assert record.status == "attention" and "title or body changed" in record.attention["reason"]


def test_a_closed_pr_or_a_moved_head_never_gets_a_deferred_review(b4: B4Rig) -> None:
    task_limit(b4)
    review_deferred(b4)
    b4.pub.tracker.update_pull_request(b4.pr, state="closed")
    clear(b4.store, b4.scope(), actor="operator", reason="test", now=b4.now(), apply=True)
    cli = CLI(answer())
    report = b4.review(cli)
    assert cli.requests == 0 and "is closed: nothing is reviewed" in report.attention[0]


def test_shared_availability_never_approves_or_publishes_anything(b4: B4Rig) -> None:
    cli = CLI(PLAN_OK)
    number = b4.request_plan()
    b4.plan(cli)
    record = b4.plan_record(number)
    assert record.status == "published" and record.approval is None   # a person still approves the plan
    assert pd.LABEL_APPROVED not in b4.labels(number) and not b4.kinds("intake-approved")[1:]


# -- 4. the single probe ----------------------------------------------------------------------------------------------

def due(b4: B4Rig) -> None:
    """An expired, unresolved limit: one probe is due."""
    planning_limit(b4)
    b4.now.at = LIMIT_RESET + 120
    assert b4.state() == PROBE_DUE


def test_one_probe_per_subscription_and_a_valid_plan_resolves_it(b4: B4Rig) -> None:
    b4.ensure_pr()
    due(b4)
    seen: dict[str, Any] = {}

    def meanwhile(_prompt: str) -> list[dict[str, Any]]:
        seen["state"] = b4.state()
        competing = CLI(answer())
        seen["report"] = b4.review(competing)                          # the planner probes: the review waits
        seen["requests"] = competing.requests
        return PLAN_OK
    cli = CLI(meanwhile)
    b4.now.at += 3600                                                  # the planning wait is over
    b4.plan(cli)
    assert seen["state"] == PROBING and seen["requests"] == 0 and seen["report"].status == "waiting-subscription"
    assert RUN_TAG_ENV in cli.envs[0]                                   # the planner's processes carry its tag
    scope = load(b4.store).scopes[b4.scope()]
    assert b4.state() == AVAILABLE and scope["resolved"]["holder"].startswith("planning:")
    after = CLI(answer())
    b4.review(after)
    assert after.requests == 1


def test_an_invalid_answer_cancellation_or_timeout_never_resolves(b4: B4Rig) -> None:
    due(b4)
    b4.now.at += 3600
    cli = CLI(PLAN_REFUSED, "timeout")
    b4.plan(cli)
    assert cli.requests == 2 and b4.state() == PROBE_DUE                # refused, then timed out: both inconclusive
    released = [h for h in load(b4.store).scopes[b4.scope()]["history"] if h["kind"] == "probe-released"]
    assert [h["outcome"] for h in released][-2:] == ["inconclusive", "inconclusive"]
    b4.review(CLI("cancelled"))
    assert b4.state() == PROBE_DUE                                      # a cancelled reviewer: inconclusive too


@pytest.mark.parametrize(("verdict", "findings", "outcome", "after"), [
    ("request_changes", (finding("major"),), "REQUEST_CHANGES", AVAILABLE), ("pass", (), "PASS", AVAILABLE),
    ("request_changes", (), "ERROR", PROBE_DUE)])                      # contradictory: no blocking finding
def test_only_a_valid_review_answer_resolves_the_probe(b4: B4Rig, verdict: str, findings: tuple, outcome: str,
                                                       after: str) -> None:
    due(b4)
    cli = CLI(*[answer(verdict, *findings)] * 2)
    b4.review(cli)
    assert b4.entry()["outcome"] == outcome and b4.state() == after


def test_a_success_resolves_only_its_generation(b4: B4Rig) -> None:
    b4.ensure_pr()
    due(b4)

    def meanwhile(prompt: str) -> str:
        extend(b4, b4.now() + 3600)                                    # a newer limit while the review probes
        return answer()(prompt)
    b4.review(CLI(meanwhile))
    assert b4.entry()["outcome"] == "PASS" and b4.state() == COOLING   # the newer observation stays in force
    planning_deferred(b4)


def test_an_operator_clear_lets_the_components_resume(b4: B4Rig) -> None:
    review_limit(b4)
    planning_deferred(b4)
    rows = clear(b4.store, b4.scope(), actor="operator", reason="the subscription was upgraded", now=b4.now(),
                 apply=True)
    assert rows and b4.state() == AVAILABLE
    task = b4.run_task(API_WRITE)
    assert task.state is TaskState.VERIFIED


# -- 5. fail closed, unverified, disabled ------------------------------------------------------------------------------

def test_an_unreadable_record_defers_planning_and_review(b4: B4Rig) -> None:
    planning_limit(b4)
    (directory(b4.store.root) / "availability.json").write_text("{", encoding="utf-8")
    b4.now.at = T0 + 7 * 86400
    review_deferred(b4)
    cli = CLI(PLAN_OK)
    number = b4.request_plan()
    b4.plan(cli)
    assert cli.requests == 0 and not (b4.plan_record(number) and b4.plan_record(number).attempts)


def test_an_unverified_identity_keeps_local_recovery_only(b4: B4Rig) -> None:
    task_limit(b4)
    b4.login.verified = False
    cli = CLI(limited())
    b4.review(cli)                                                     # no shared check, no shared record
    assert cli.requests == 1 and b4.entry()["subscription_wait"]       # the local wait still applies
    assert [o["component"] for o in load(b4.store).scopes[b4.scope()]["observations"]] == ["task"]


def test_disabled_shared_availability_changes_nothing(repo: Path, state_dir: Path, github_origin: Path, agent: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    rig = B4Rig(repo, state_dir, github_origin, agent, monkeypatch, config=b4_config(agent, shared=False))
    review_limit(rig)
    planning_limit(rig)
    assert not directory(rig.store.root).exists()
    assert not [e for e in rig.store.events() if e["kind"].startswith("subscription-")]
    assert not gate_for(rig.store, rig.config, "review", "k", "s")


# -- 6. crashes, restarts and reconciliation ---------------------------------------------------------------------------

class Killed(BaseException):
    """The process dies (nothing after this point runs)."""


class Dies(CLI):
    """The CLI writes its output, then the process that ran it dies before anything is recorded."""

    def __call__(self, *args: Any, **kwargs: Any) -> Supervision:
        super().__call__(*args, **kwargs)
        raise Killed


def test_a_planner_cut_short_after_its_limit_is_recovered_by_the_next_pass(b4: B4Rig) -> None:
    number = b4.request_plan()
    with pytest.raises(Killed):
        b4.plan(Dies(limited()))
    assert b4.state() == AVAILABLE and not load(b4.store).scopes.get(b4.scope(), {}).get("probe")
    later = CLI(PLAN_OK)
    b4.now.at += 30
    b4.plan(later)                                                     # reconciled first, then held back
    [obs] = load(b4.store).scopes[b4.scope()]["observations"]
    assert obs["recorded_by"] == "recovery" and obs["component"] == "planning" and later.requests == 0
    assert b4.kinds(SETTLED_EVENT)[-1]["recorded_by"] == "recovery"
    b4.plan(later)                                                     # idempotent: nothing recorded twice
    assert len(load(b4.store).scopes[b4.scope()]["observations"]) == 1
    assert b4.plan_record(number).attempts == 1                    # the interrupted run stays counted (W4.5)


def test_reconciliation_never_resurrects_a_cleared_limit(b4: B4Rig) -> None:
    extend(b4, T0 + 100, "old")                                        # an older limit, over at T0 + 100
    b4.now.at = T0 + 200
    b4.request_plan()
    with pytest.raises(Killed):
        b4.plan(Dies(limited()))                                       # the probe's CLI reports a limit; it dies
    assert load(b4.store).scopes[b4.scope()]["probe"] is None           # released (never a success), output kept
    b4.now.at += 10
    assert clear(b4.store, b4.scope(), actor="operator", reason="checked by hand", now=b4.now(), apply=True)["applied"]
    b4.now.at += 10
    b4.plan(CLI(PLAN_OK))                                              # the CLI's limit predates the clear
    assert b4.state() == AVAILABLE
    assert [o["id"] for o in load(b4.store).scopes[b4.scope()]["observations"]] == ["task:elsewhere:old"]
    assert [e["recorded_by"] for e in b4.kinds(SETTLED_EVENT)][:1] == ["recovery"]  # read once, never again


# -- 7. the Worker's asynchronous review -------------------------------------------------------------------------------

def worker_rig(b4: B4Rig, launcher: Launcher) -> ReviewStep:
    b4.ensure_pr()
    launcher.extra = {"FAKE_SHARED": "1", "FAKE_IDENTITY": identity()}
    step = ReviewStep(b4.coord, start=launcher, preflight=lambda: "", clock=time.time, wall=time.time)
    step.runner.reviewer = b4.reviewer(CLI())                          # its preliminary identity only
    return step


@pytest.fixture
def wlauncher(state_dir: Path) -> Any:
    found = Launcher(state_dir)
    yield found
    found.cleanup()
    review_worker._CHILDREN.clear()


def test_the_reviewer_process_records_its_limit_before_the_next_step(b4: B4Rig, wlauncher: Launcher,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    reset = int(time.time()) + 3600
    wlauncher.modes = [f"limit:{reset}"]
    step = worker_rig(b4, wlauncher)
    assert step.poll().started == [b4.feature]
    wlauncher.wait()
    [obs] = load(b4.store).scopes[b4.scope()]["observations"]          # before any later step collected it
    assert obs["component"] == "review" and obs["recorded_by"] == "run" and obs["until_epoch"] == reset + 60
    b4.now.at = time.time()
    planning_deferred(b4)
    step.poll()                                                        # collected: the local wait, no duplicate
    assert b4.entry()["subscription_wait"] and len(load(b4.store).scopes[b4.scope()]["observations"]) == 1


def test_a_worker_probe_stays_reserved_until_its_result_is_judged(b4: B4Rig, wlauncher: Launcher,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    now = time.time()
    observe(b4.store, b4.scope(), observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", None, "", ("x",)), now - 3600,
        interval_seconds=900, obs_id=observation_id("task", "old", "1"), component="task", subject="t",
        recorded_by="test"), now=now)                                  # expired: one probe due
    wlauncher.modes = ["pass"]
    step = worker_rig(b4, wlauncher)
    step.poll()
    wlauncher.wait()
    probe = load(b4.store).scopes[b4.scope()]["probe"]
    assert probe and probe["holder"].startswith("review:review-") and probe["started"]  # the process is gone …
    assert probe_status(probe, settled=settled_hook(b4.store))[0] == "active"           # … its result not judged
    b4.now.at = time.time()
    planning_deferred(b4)                                              # PROBING: no second probe
    step.poll()
    assert b4.entry()["outcome"] == "PASS" and state(b4.store, b4.scope(), time.time()) == AVAILABLE


@pytest.mark.parametrize("target", ["planning", "task"])
@pytest.mark.parametrize("mode", ["hang", "pass"])
def test_a_review_switched_off_while_it_probes_holds_nobody_back_for_ever(  # pylint: disable=too-many-arguments
        b4: B4Rig, wlauncher: Launcher, monkeypatch: pytest.MonkeyPatch, mode: str, target: str) -> None:
    """The Worker stops to apply `github.review.enabled: false` while its reviewer holds the probe: no review step will
    ever collect that result, so once the reviewer's processes are gone the next covered launch probes."""
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    now = time.time()
    observe(b4.store, b4.scope(), observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", None, "", ("x",)), now - 3600,
        interval_seconds=900, obs_id=observation_id("task", "old", "1"), component="task", subject="t",
        recorded_by="test"), now=now)                                  # expired: one probe due
    wlauncher.modes = [mode]
    worker_rig(b4, wlauncher).poll()
    on, review = b4.config, b4.config.github.review
    off = dataclasses.replace(on, github=dataclasses.replace(on.github, review=dataclasses.replace(review,
                                                                                                  enabled=False)))
    deadline = time.monotonic() + 30
    while not load(b4.store).scopes[b4.scope()]["probe"] and time.monotonic() < deadline:
        time.sleep(0.02)
    if mode == "hang":                                                 # it still runs: nobody else may probe
        assert precheck(b4.store, off, "planning", lambda: b4.planner(CLI()), time.time()) is not None
        assert shared_view(b4.store, off, time.time())["scopes"][0]["kind"] == "probing"
    review_worker.stop_reviews(b4.coord, lambda _line: None)           # the Worker's graceful stop
    wlauncher.wait()
    assert b4.entry()["status"] == "running"                           # its result is not collected …
    assert shared_view(b4.store, on, time.time())["scopes"][0]["kind"] == "probe-unsettled"
    assert shared_view(b4.store, off, time.time())["scopes"][0]["kind"] == "probe-abandoned"  # … and never will be
    b4.config = b4.coord.config = off
    b4.now.at = time.time()
    if target == "planning":
        cli, number = CLI(PLAN_OK), b4.request_plan()
        b4.plan(cli)
        assert cli.requests == 1 and b4.plan_record(number).status == "published"
        assert b4.state() == AVAILABLE                                 # it was the single probe
    else:
        b4._park(b4.feature, FeatureState.BLOCKED)
        b4.coord.runners["backend"] = NativeCliRunner(off.provider_for("backend"), off)  # type: ignore[arg-type]
        b4.coord.activate(b4.coord.plan(FeatureSpec("w4", "W4", (TaskSpec("api", "backend", "API"),))).id)
        steer(b4.agent, API_WRITE)
        task = b4.store.load_task("w4.api")
        assert task_availability.candidates(b4.coord, [task], {}, time.time()) == ([task], None)  # selected again
        assert b4.state() == PROBE_DUE                                 # released, never as a success
    b4.coord.config = on                                               # switched on again: the old result is collected
    b4._park(b4.feature, FeatureState.REVIEW)
    before = b4.state()
    step = ReviewStep(b4.coord, start=None, preflight=lambda: "", clock=time.time, wall=time.time)
    step.runner.reviewer = b4.reviewer(CLI())
    step._watch_all(review_worker.ReviewStepReport())
    assert not b4.entry()["running"] and b4.state() == before          # … and changes nothing in the shared record


def test_a_worker_reviewer_on_another_cooling_account_gives_its_attempt_back(b4: B4Rig, wlauncher: Launcher,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    now = time.time()
    observe(b4.store, b4.scope(ACCOUNT_B), observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", now + 3600, "cli-epoch", ("x",)), now,
        interval_seconds=900, obs_id=observation_id("task", "b", "1"), component="task", subject="t",
        recorded_by="test"), now=now)
    wlauncher.modes = ["pass"]
    step = worker_rig(b4, wlauncher)                                   # the service's preliminary identity: A
    wlauncher.extra["FAKE_IDENTITY"] = identity(ACCOUNT_B)             # the process's own login: B (cooling)
    waited(b4)
    step.poll()
    wlauncher.wait()
    b4.login.account = ACCOUNT_B                                       # (re-logged in: the service's next check sees B)
    step.poll()                                                        # collected; the forgotten identity re-probed
    entry = b4.entry()
    assert entry["attempts"] == 0 and entry["attempt_log"][-1]["status"] == "shared-deferral"
    assert not entry["unavailable_since"] and entry["status"] == "pending" and len(wlauncher.calls) == 1
    assert entry["subscription_wait"]["resumed_at"] is None             # its own wait still waits


def waited(b4: B4Rig) -> None:
    """The review entry waited for the subscription (W4.8.2) and its own wait is over now (a record write)."""
    unavailable = FakeReviewer(ReviewResult("unavailable", error="the CLI is being updated"))
    review = ReviewRunner(b4.coord, reviewer=unavailable, clock=time.time)   # (no identity: no shared check)
    review.run(b4.feature, apply=True)                                 # the entry exists; its attempt given back
    record = load_review(b4.store, b4.feature)
    assert record is not None and unavailable.requests
    since = time.time() - 600
    review._update(b4.feature, str(record.current), lambda e: e.update(unavailable_since=None, subscription_wait={
        "since": "x", "since_epoch": since, "until": "x", "until_epoch": since + 60, "resumed_at": None,
        "notices": 1, "message": "limit", "reliable": False, "provider": "claude", "model": "default"}))


def test_the_worker_holds_a_shared_deferral_back_without_a_github_request(b4: B4Rig, wlauncher: Launcher,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    extend_at(b4, time.time())
    step = worker_rig(b4, wlauncher)
    with github_requests(b4.pub) as calls:
        report = step.poll()
    assert not report.started and not wlauncher.calls and not calls


def test_a_limit_the_reviewer_process_could_not_record_is_recorded_when_collected(
        b4: B4Rig, wlauncher: Launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    reset = int(time.time()) + 3600
    wlauncher.modes = [f"limit:{reset}"]
    step = worker_rig(b4, wlauncher)
    wlauncher.extra["FAKE_UNRECORDED"] = "1"
    step.poll()
    wlauncher.wait()
    assert not load(b4.store).scopes.get(b4.scope(), {}).get("observations")  # busy: carried in result.json
    step.poll()
    [obs] = load(b4.store).scopes[b4.scope()]["observations"]
    assert obs["recorded_by"] == "run" and obs["until_epoch"] == reset + 60
    assert [e["recorded_by"] for e in b4.kinds(SETTLED_EVENT)] == ["settlement"]


def test_a_reviewer_process_dying_after_its_limit_is_reconciled(b4: B4Rig, wlauncher: Launcher,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (task_availability, component_availability):
        monkeypatch.setattr(module, "CLOCK", time.time)
    reset = int(time.time()) + 3600
    wlauncher.modes = [f"limit-crash:{reset}"]
    step = worker_rig(b4, wlauncher)
    step.poll()
    wlauncher.wait()
    assert not load(b4.store).scopes.get(b4.scope(), {}).get("observations")  # nothing recorded: it died
    step.poll()                                                        # collected: an interrupted attempt
    step.poll()                                                        # reconciled from its own CLI output
    [obs] = load(b4.store).scopes[b4.scope()]["observations"]
    assert obs["recorded_by"] == "recovery" and obs["until_epoch"] == reset + 60
    assert not load(b4.store).scopes[b4.scope()]["probe"]


# -- 8. the launch boundaries themselves -------------------------------------------------------------------------------

def test_the_planner_admits_after_its_login_check_and_before_its_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                    agent: Path) -> None:
    store = StateStore(tmp_path / "state")
    config = b4_config(agent)
    now = Now()
    monkeypatch.setattr(component_availability, "CLOCK", now)
    login, cli = Login(), CLI(PLAN_OK)
    with store.transaction():
        scope = scope_of(store)
    observe(store, scope, observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", T0 + 600, "cli-epoch", ("x",)), T0,
        interval_seconds=900, obs_id=observation_id("review", "x", "1"), component="review", subject="r",
        recorded_by="test"), now=T0)
    planner = ClaudeCodePlanner(config, probe=lambda _p: PROBE, auth_check=login, run=cli, clock=now)
    request = PlannerRequest("issue-9", 9, "plan it", {"type": "object"}, tmp_path / "runs", 60,
                             gate=gate_for(store, config, "planning", "issue-9", "plan request of #9", clock=now))
    result = planner.plan(request)
    assert result.status == "deferred" and cli.requests == 0 and result.details[DEFERRAL_DETAIL]
    now.at = T0 + 700
    request.gate = gate_for(store, config, "planning", "issue-9", "plan request of #9", clock=now)
    result = planner.plan(request)
    assert result.status == "ok" and cli.requests == 1 and cli.envs[0][RUN_TAG_ENV] == request.gate.env[RUN_TAG_ENV]
    assert load(store).scopes[scope]["probe"]["started"]               # the probe started before the CLI


def test_the_reviewer_defers_as_a_given_back_attempt_and_m4_has_no_gate(tmp_path: Path, agent: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    store = StateStore(tmp_path / "state")
    config = b4_config(agent)
    now = Now()
    monkeypatch.setattr(component_availability, "CLOCK", now)
    with store.transaction():
        scope = scope_of(store)
    observe(store, scope, observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", T0 + 600, "cli-epoch", ("x",)), T0,
        interval_seconds=900, obs_id=observation_id("task", "x", "1"), component="task", subject="t",
        recorded_by="test"), now=T0)
    cli = CLI(answer())
    reviewer = ClaudeCodeReviewer(config, probe=lambda _p: PROBE, auth_check=Login(), run=cli, clock=now)
    run_dir = tmp_path / "state" / "runs" / "review" / "k" / "attempt-1"
    run_dir.mkdir(parents=True)
    result = reviewer.review(ReviewRequest("k", f"Reviewed head: {'a' * 40}", {"type": "object"}, run_dir, 60,
                                           gate=gate_for(store, config, "review", "k", "review k", clock=now)))
    assert result.status == "cancelled" and result.details[DEFERRAL_DETAIL] and cli.requests == 0
    seen: list[Any] = []

    class Spy:  # pylint: disable=too-few-public-methods
        """W4.7 M4's reviewer seen from run_exec."""

        def review(self, request: ReviewRequest) -> Any:
            seen.append(request.gate)
            return ReviewResult("cancelled", error="spy")
    (run_dir.parent / "attempt-2").mkdir()
    exchange = run_dir.parent / "attempt-2"
    (exchange / "request.json").write_text(json.dumps({
        "schema": 1, "key": "k", "attempt": 2, "tag": "review-0123456789abcdef", "feature": "f", "prompt": "p",
        "answer_schema": {}, "timeout_seconds": 60, "files": {}, "notes": [], "input_sha256": "x",
        "created_at": "now"}), encoding="utf-8")
    run_exec(config, tmp_path / "state", exchange, reviewer=Spy(), environ={REVIEW_TAG_ENV: "review-0123456789abcdef"},
             cancelled=lambda: False, echo=lambda _line: None, refusal="")  # W4.7 M4's call: its own rule
    assert seen == [None]


def test_a_review_probe_whose_result_is_not_collected_stays_active(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    with store.transaction():
        store.save_record("review", ReviewRecord.from_dict({
            "schema_version": 1, "id": "f", "issue_number": 1, "current": "k", "revision": 0, "updated_at": "now",
            "entries": [{"key": "k", "status": "running", "running": {"tag": "review-00aa"}}]}))
    gone = {"pid": 999999, "start_ticks": 1, "boot_id": "b"}
    probe = {"holder": "review:review-00aa", "reserver": gone, "tags": [], "started": {"process": gone, "tags": []}}
    hook = settled_hook(store)
    assert probe_status(probe, alive=lambda _i: False, tagged=lambda *_a: [], settled=hook)[0] == "active"
    other = {**probe, "holder": "review:review-00bb"}
    assert probe_status(other, alive=lambda _i: False, tagged=lambda *_a: [], settled=hook)[0] == "abandoned"
    fg = {**probe, "holder": "review:k:revi-00cc"}
    assert probe_status(fg, alive=lambda _i: False, tagged=lambda *_a: [], settled=hook)[0] == "abandoned"


# -- 9. coverage, probe ends, release retries, reconciliation limits ---------------------------------------------------

def test_only_a_claude_code_planner_or_reviewer_is_covered(agent: Path) -> None:
    config = b4_config(agent)
    codex = SimpleNamespace(provider="codex")              # (the configuration refuses it; covered() checks anyway)
    other = SimpleNamespace(worker=config.worker, providers=config.providers,
                            github=SimpleNamespace(planning=codex, review=codex))
    assert covered(config, "planning") and covered(config, "review")
    assert not covered(other, "planning") and not covered(other, "review")
    assert not covered(b4_config(agent, shared=False), "review")


def test_a_probe_that_hits_the_limit_ends_with_it(b4: B4Rig) -> None:
    due(b4)
    b4.now.at += 3600                                                  # the planning wait is over too
    b4.plan(CLI(limited(b4.now() + 3600)))
    history = load(b4.store).scopes[b4.scope()]["history"]
    assert [h for h in history if h["kind"] == "probe-released"][-1]["outcome"] == "limit"
    assert b4.state() == COOLING


def test_a_release_that_could_not_be_written_is_retried(b4: B4Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    due(b4)
    b4.now.at += 3600
    real = component_availability.release

    def busy(*_args: Any, **_kwargs: Any) -> str:
        raise LockBusyError("coordinator.lock is busy")
    monkeypatch.setattr(component_availability, "release", busy)
    b4.plan(CLI(PLAN_REFUSED, PLAN_REFUSED))                           # inconclusive twice — not released yet
    assert load(b4.store).scopes[b4.scope()]["probe"] is not None
    monkeypatch.setattr(component_availability, "release", real)
    assert precheck(b4.store, b4.config, "review", lambda: b4.reviewer(CLI()), b4.now()) is None
    assert load(b4.store).scopes[b4.scope()]["probe"] is None and b4.state() == PROBE_DUE


def test_reconciliation_waits_while_a_run_s_processes_live(b4: B4Rig) -> None:
    b4.request_plan()
    with pytest.raises(Killed):
        b4.plan(Dies(limited()))
    [bound] = b4.kinds(ADMITTED_EVENT)
    sleeper = subprocess.Popen(["sleep", "60"], env={"PATH": "/usr/bin:/bin", bound["tag"][0]: bound["tag"][1]},  # pylint: disable=consider-using-with
                               start_new_session=True)
    try:
        assert not reconcile(b4.store, b4.config, "planning", now=b4.now())  # its CLI may still be writing
    finally:
        sleeper.kill()
        sleeper.wait()
    assert reconcile(b4.store, b4.config, "planning", now=b4.now()) == {bound["holder"]: "limit"}


def test_only_a_reviewer_s_own_untouched_output_is_read_back(b4: B4Rig, tmp_path: Path) -> None:
    run = b4.store.root / "runs" / "review" / "k" / "attempt-1"
    run.mkdir(parents=True)
    events = limited()
    events[0] = {**events[0], "tools": ["StructuredOutput", "Bash"]}   # an operational tool was offered
    (run / "stdout.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    bound = {"component": "review", "run": "runs/review/k/attempt-1", "model": "", "tag": ["FC_REVIEW_RUN", "r-1"]}
    assert run_limit(b4.store, bound) is None
    (run / "stdout.jsonl").write_text("".join(json.dumps(e) + "\n" for e in limited()), encoding="utf-8")
    assert run_limit(b4.store, bound) is not None
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "stdout.jsonl").write_text("".join(json.dumps(e) + "\n" for e in limited()), encoding="utf-8")
    assert run_limit(b4.store, {**bound, "run": "../outside"}) is None   # never outside the state directory
    assert run_limit(b4.store, {**bound, "run": str(outside)}) is None


def test_a_late_deferral_after_a_planner_run_in_the_same_pass_keeps_the_wait_resumed(b4: B4Rig) -> None:
    number = b4.request_plan()
    b4.plan(CLI(limited(T0 + 600)))                                    # the request waits until T0 + 660
    clear(b4.store, b4.scope(), actor="operator", reason="test", now=b4.now(), apply=True)
    b4.now.at = T0 + 700

    def refused_then_limited(_prompt: str) -> list[dict[str, Any]]:
        extend(b4, b4.now() + 3600, "meanwhile")                       # another component's limit meanwhile
        return PLAN_REFUSED
    cli = CLI(refused_then_limited, PLAN_OK)
    b4.plan(cli)
    record = b4.plan_record(number)
    assert cli.requests == 1 and record.attempts == 1                  # the deferred second attempt is given back
    assert record.request["subscription_wait"]["resumed_at"]           # a planner run reached the CLI: resumed


def test_a_reservation_is_released_when_its_admission_cannot_be_completed(b4: B4Rig,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    due(b4)
    b4.now.at += 3600

    def busy(*_args: Any, **_kwargs: Any) -> None:
        raise LockBusyError("coordinator.lock is busy")
    monkeypatch.setattr(component_availability, "admitted", busy)      # the run's binding cannot be written
    cli = CLI(PLAN_OK)
    [waiting] = b4.store.list_records("plan")                          # the request due() left waiting
    b4.plan(cli)
    assert cli.requests == 0 and b4.plan_record(waiting["issue_number"]).attempts == 0  # deferred, given back
    assert load(b4.store).scopes[b4.scope()]["probe"] is None and b4.state() == PROBE_DUE


def test_a_probe_whose_admission_could_not_be_completed_is_released_at_once(tmp_path: Path, agent: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """The probe is reserved and started, then the run's binding cannot be written: the run does not start, and the
    reservation it made is released then and there (never a success) — a long-lived Worker process would otherwise
    keep it, alive, as an active probe."""
    store = StateStore(tmp_path / "state")
    config = b4_config(agent)
    now = Now(T0 + 700)                                                  # the cooldown is over: one probe is due
    monkeypatch.setattr(component_availability, "CLOCK", now)
    with store.transaction():
        scope = scope_of(store)
    observe(store, scope, observation(
        SubscriptionLimit("You've hit your 5-hour limit", "five_hour", T0 + 600, "cli-epoch", ("x",)), T0,
        interval_seconds=900, obs_id=observation_id("review", "x", "1"), component="review", subject="r",
        recorded_by="test"), now=T0)

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise StateDirError("events.jsonl could not be written")
    monkeypatch.setattr(component_availability, "admitted", broken)
    cli = CLI(PLAN_OK)
    planner = ClaudeCodePlanner(config, probe=lambda _p: PROBE, auth_check=Login(), run=cli, clock=now)
    request = PlannerRequest("issue-9", 9, "plan it", {"type": "object"}, tmp_path / "runs", 60,
                             gate=gate_for(store, config, "planning", "issue-9", "plan request of #9", clock=now))
    result = planner.plan(request)
    assert result.status == "deferred" and cli.requests == 0
    scoped = load(store).scopes[scope]
    assert scoped["probe"] is None and scoped["resolved"] is None       # released, never as a recovery
    assert [h["outcome"] for h in scoped["history"] if h["kind"] == "probe-released"] == ["inconclusive"]


def test_a_foreground_reviewer_cut_short_after_its_limit_is_recovered_by_the_next_run(b4: B4Rig) -> None:
    with pytest.raises(Killed):
        b4.review(Dies(limited()))                                     # the CLI reports a limit; its process dies
    assert b4.state() == AVAILABLE
    later = CLI(answer())
    b4.now.at += 30
    b4.review(later)                                                   # reconciled first, then held back
    [obs] = load(b4.store).scopes[b4.scope()]["observations"]
    assert obs["recorded_by"] == "recovery" and obs["component"] == "review" and later.requests == 0
    assert b4.kinds(SETTLED_EVENT)[-1]["recorded_by"] == "recovery"
