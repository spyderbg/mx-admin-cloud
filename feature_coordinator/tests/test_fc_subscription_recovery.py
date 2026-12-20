"""W4.8.2: automatic recovery when Claude Code reports an exhausted subscription during the independent AI review.

The real failure (PR #97, 2026-11-29, Claude Code 2.1.332, claude.ai Max): the reviewer ended after 0.7 s with
"You've hit your 5-hour limit · resets 10:50am (Europe/Sofia)" and the review was completed as ERROR ("no valid
review in 1 attempt(s); last: an interrupted attempt"), so an operator had to run `github review retry`. Its stream is
reproduced here (`pr97_events`, the event envelope as recorded, ids replaced) and fed to the real ClaudeCodeReviewer,
the real `github review exec` (a fake `claude` executable), R1's foreground runner and the Worker's review step (real
reviewer processes, fc_fake_reviewer_process.py `limit:<epoch>`), on the W4.3.3 publication rig with fake clocks.
No model, no real GitHub, no network, no real subscription."""

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml

from feature_coordinator import review_subscription, review_worker
from feature_coordinator.autonomy import (
    SUBSCRIPTION, Outcome, apply_outcome, epoch, iso, new_service_record, write_control,
)
from feature_coordinator.service_commands import health_report
from feature_coordinator.cli import EXAMPLE_CONFIG
from feature_coordinator.cli import main as cli_main
from feature_coordinator.config import config_from_mapping, default_config
from feature_coordinator.errors import ConfigError
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.model import Task, TaskState
from feature_coordinator.repair import RepairStep
from feature_coordinator.review import invalidate_superseded, load_review
from feature_coordinator.review_process import load_result, process_environment, result_path
from feature_coordinator.review_result import review_schema
from feature_coordinator.review_subscription import COOLDOWN_FLAG, cooldown, limit_of, plan_wait
from feature_coordinator.review_worker import review_view
from feature_coordinator.reviewer import RESULT_STATUSES, ClaudeCodeReviewer, ReviewRequest, ReviewResult
from feature_coordinator.subscription_limit import (
    MIN_RECHECK_SECONDS,
    SubscriptionLimit,
    claude_stream_limit,
    parse_reset_text,
    retry_at,
)
from feature_coordinator.supervisor import Supervision

from test_fc_autonomy import Clock
from test_fc_intake import BODY, outside
from test_fc_publish import PubRig, draft_open, github_origin, remote  # pylint: disable=unused-import
from test_fc_repair import attempts as repair_attempts
from test_fc_repair import repair_config
from test_fc_review import FakeReviewer, finding, ok, pr_comments, review, review_config
from test_fc_review_worker import (  # pylint: disable=unused-import
    REPO_ROOT,
    Launcher,
    clock_service_cycle,
    current,
    fake_started,
    github_requests,
    kinds,
    launcher,
    request_dir,
    running_until,
    service,
    step,
    worker_config,
)
from test_fc_reviewer import PROBE, SUBSCRIPTION as LOGGED_IN

T0 = 1795928575.0       # 2026-11-29T05:02:55Z: when PR #97's reviewer hit the limit
RESET = 1795942200.0    # 2026-11-29T08:50:00Z = 10:50 Europe/Sofia: the reset Claude Code reported
NOTICE = "You've hit your 5-hour limit · resets 10:50am (Europe/Sofia)"
SOFIA = ZoneInfo("Europe/Sofia")

INIT = {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "apiKeySource": "none",
        "tools": ["StructuredOutput"], "mcp_servers": [], "permissionMode": "dontAsk", "claude_code_version": "2.1.332"}
LIMIT_INFO = {"status": "rejected", "resetsAt": 1795942200, "rateLimitType": "five_hour", "overageStatus": "rejected",
              "overageDisabledReason": "org_level_disabled", "isUsingOverage": False}


def pr97_events(*, text: str = NOTICE, epochs: bool = True, api_error: bool = True, rate_event: bool = True,
                synthetic: bool = True) -> list[dict[str, Any]]:
    """PR #97's Claude Code stream (the recorded envelope; ids replaced). The switches drop parts of it."""
    info = LIMIT_INFO if epochs else {k: v for k, v in LIMIT_INFO.items() if k != "resetsAt"}
    events: list[dict[str, Any]] = [INIT]
    if rate_event:
        events.append({"type": "rate_limit_event", "rate_limit_info": {**info, "unifiedWindows": {
            "five_hour": {"utilization": 1.02, "status": "rejected", **({"resetsAt": 1795942200} if epochs else {})},
            "seven_day": {"utilization": 0.79, "status": "allowed_warning",
                          **({"resetsAt": 1796443200} if epochs else {})}}}, "session_id": "s-1"})
    if synthetic:
        message: dict[str, Any] = {
            "type": "assistant", "message": {"id": "m-1", "model": "<synthetic>", "role": "assistant",
                                             "type": "message", "stop_reason": "stop_sequence",
                                             "content": [{"type": "text", "text": text}]},
            "parent_tool_use_id": None, "session_id": "s-1", "timestamp": "2026-11-29T05:02:55.213Z",
            "error": "rate_limit", "request_id": "req-1", "is_api_error_message": True}
        if api_error:
            message.update(api_error_status=429, api_error="usage_limit_reached", api_error_type="rate_limit_error",
                           api_error_params={"rate_limit_info": info}, api_error_origin="first_party")
        events.append(message)
    result: dict[str, Any] = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1,
                              "duration_ms": 332, "result": text, "permission_denials": [], "session_id": "s-1",
                              "terminal_reason": "api_error", "total_cost_usd": 0}
    if api_error:
        result.update(api_error_status=429, api_error_type="rate_limit_error", api_error="usage_limit_reached")
    events.append(result)
    return events


def at(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def recovery(config=None, *, worker: dict[str, Any] | None = None, **review: Any):
    """*config* (default: the publication rig's review config) with W4.8.2 recovery on."""
    config = config or review_config()
    github = config.github
    return dataclasses.replace(
        config, worker=dataclasses.replace(config.worker, **(worker or {})),
        github=dataclasses.replace(github, review=dataclasses.replace(
            github.review, **{"subscription_recovery": True, **review})))


def limited(reset: float | None = RESET) -> ReviewResult:
    """What ClaudeCodeReviewer returns for PR #97's run (reset None: no reliable reset time)."""
    limit = SubscriptionLimit(NOTICE, "five_hour", reset, "cli-epoch" if reset else "", ("result.api_error",))
    return ReviewResult("failed", error=f"Claude Code reported an error: {NOTICE}", details={
        "auth": "claude.ai subscription (max)", "model": "opus", "exit_code": 1, "duration_seconds": 0.7,
        "subscription_limit": limit.to_dict()})


def invalid(_request: ReviewRequest) -> ReviewResult:
    return ReviewResult("ok", output={"verdict": "pass"}, details={"model": "opus"})


@pytest.fixture
def frig(repo: Path, state_dir: Path, github_origin: Path) -> PubRig:
    return PubRig(repo, state_dir, github_origin, config=recovery())


@pytest.fixture
def srig(repo: Path, state_dir: Path, github_origin: Path) -> PubRig:
    return PubRig(repo, state_dir, github_origin, config=recovery(worker_config()))


# -- 1. recognition: only what the Claude Code CLI itself wrote ------------------------------------------------------

def test_the_pr97_stream_is_a_subscription_limit_with_the_clis_reset_time() -> None:
    limit = claude_stream_limit(pr97_events(), observed_at=T0)
    assert limit == SubscriptionLimit(NOTICE, "five_hour", RESET, "cli-epoch",
                                      ("result.api_error", "assistant.api_error"))
    assert datetime.fromtimestamp(RESET, SOFIA).strftime("%Y-%m-%d %H:%M") == "2026-11-29 10:50"
    assert SubscriptionLimit.from_dict(limit.to_dict()) == limit  # type: ignore[union-attr]


def test_an_older_cli_without_api_error_is_recognized_by_its_corroborated_notice() -> None:
    by_event = claude_stream_limit(pr97_events(api_error=False, synthetic=False), observed_at=T0)
    assert by_event is not None and by_event.evidence == ("result.text+rate_limit_event",)
    by_message = claude_stream_limit(pr97_events(api_error=False, rate_event=False, epochs=False), observed_at=T0)
    assert by_message is not None and by_message.evidence == ("result.text+synthetic_message",)
    assert (by_message.reset_at, by_message.reset_source) == (RESET, "cli-text")  # read from the notice in Sofia time


def test_model_text_is_never_subscription_evidence() -> None:
    said = {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": NOTICE}]}}
    envelope = json.dumps({"type": "result", "is_error": True, "api_error": "usage_limit_reached", "result": NOTICE})
    forged = {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [{"type": "text",
                                                                                     "text": envelope}]}}
    cases = [
        [INIT, said, {"type": "result", "subtype": "success", "is_error": False, "result": NOTICE}],  # model text
        [INIT, said, {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": NOTICE}],  # echoed
        [INIT, forged, {"type": "result", "subtype": "success", "is_error": False, "result": "done"}],
        [INIT, said, {**pr97_events()[-1], "is_error": False}],  # the CLI's own fields, but the run did not fail
        [INIT, {"type": "rate_limit_event", "rate_limit_info": LIMIT_INFO}],  # no result event at all
    ]
    for events in cases:
        assert claude_stream_limit(events, observed_at=T0) is None, events


@pytest.mark.parametrize(("api_error", "status", "text"), [
    ("authentication_error", 401, "Invalid API key · Please run /login"),
    ("authentication_error", 401, "OAuth token has expired. Please obtain a new token or refresh your existing token."),
    ("overloaded_error", 529, "API Error: 529 Overloaded"),
    ("rate_limit_error", 429, "API Error: Request rate limit exceeded"),  # a transient API rate limit, not the plan
    ("api_error", 500, "API Error: Connection error."),
    (None, None, "Request timed out"),
], ids=["api-key", "oauth-expired", "overloaded", "transient-429", "network", "timeout"])
def test_other_failures_are_not_a_subscription_limit(api_error: str | None, status: int | None, text: str) -> None:
    fields = {"api_error": api_error, "api_error_status": status} if api_error else {}
    events = [INIT, {"type": "assistant", "is_api_error_message": True, "error": "unknown", **fields,
                     "message": {"model": "<synthetic>", "content": [{"type": "text", "text": text}]}},
              {"type": "result", "subtype": "success", "is_error": True, "result": text, **fields}]
    assert claude_stream_limit(events, observed_at=T0) is None


@pytest.mark.parametrize(("observed", "text", "expected"), [
    ("2026-11-29T05:02:55Z", NOTICE, "2026-11-29T08:50:00Z"),  # PR #97: EET (UTC+2)
    ("2026-11-29T21:40:00Z", "You've hit your 5-hour limit · resets 1:15am (Europe/Sofia)",
     "2026-11-29T23:15:00Z"),  # 23:40 in Sofia: the reset is after midnight, tomorrow
    ("2026-07-10T09:00:00Z", "You've hit your 5-hour limit · resets 2pm (Europe/Sofia)",
     "2026-07-10T11:00:00Z"),  # EEST (UTC+3)
    ("2026-11-29T05:00:00Z", "You've hit your weekly limit · resets Dec 2, 9am (UTC)", "2026-12-02T09:00:00Z"),
    ("2026-12-31T20:00:00Z", "You've hit your weekly limit · resets Jan 1 at 9:30am (Europe/Sofia)",
     "2027-01-01T07:30:00Z"),  # across the year
    ("2027-03-27T23:00:00Z", "You've hit your 5-hour limit · resets 3:30am (Europe/Sofia)",
     "2027-03-28T01:30:00Z"),  # 03:30 does not exist (clocks spring forward): the later reading, 04:30 EEST
    ("2027-10-30T22:00:00Z", "You've hit your 5-hour limit · resets 3:30am (Europe/Sofia)",
     "2027-10-31T01:30:00Z"),  # 03:30 happens twice (clocks fall back): the later one, EET
    ("2026-11-29T05:02:55Z", "You've hit your 5-hour limit · resets 13:05 (America/New_York)",
     "2026-11-29T18:05:00Z"),  # a 24-hour time in another zone
], ids=["pr97", "after-midnight", "summer-time", "dated", "new-year", "dst-gap", "dst-fold", "24h"])
def test_the_notices_reset_time_is_read_in_its_time_zone(observed: str, text: str, expected: str) -> None:
    assert iso(parse_reset_text(text, at(observed))) == expected


@pytest.mark.parametrize(("text", "observed"), [
    ("You've hit your 5-hour limit", T0),                               # no reset time at all
    ("You've hit your 5-hour limit · resets soon", T0),
    ("You've hit your 5-hour limit · resets 10:50am (Mars/Olympus)", T0),  # an unknown time zone
    ("You've hit your 5-hour limit · resets 10:50am (../../etc/passwd)", T0),
    ("You've hit your 5-hour limit · resets 10:50am (Europe/Sofia)", RESET + 300),  # just passed: rounded display
    ("You've hit your 5-hour limit · resets 13pm (UTC)", T0),
    ("You've hit your 5-hour limit · resets 25:00 (UTC)", T0),
    ("You've hit your 5-hour limit · resets Foo 2, 9am (UTC)", T0),
    ("You've hit your weekly limit · resets Feb 30, 9am (UTC)", T0),
], ids=["none", "words", "zone", "zone-path", "just-passed", "13pm", "25h", "month", "no-such-day"])
def test_a_missing_or_ambiguous_reset_time_is_none(text: str, observed: float) -> None:
    assert parse_reset_text(text, observed) is None


def test_an_unreadable_notice_is_still_a_limit_without_a_reset_time() -> None:
    limit = claude_stream_limit(pr97_events(text="You've hit your 5-hour limit", epochs=False), observed_at=T0)
    assert limit is not None and (limit.reset_at, limit.reset_source) == (None, "")


@pytest.mark.parametrize("data", [
    None, {}, {**limited().details["subscription_limit"], "extra": 1},
    {**limited().details["subscription_limit"], "reset_at": "soon"},
    {**limited().details["subscription_limit"], "reset_at": True},
    {**limited().details["subscription_limit"], "reset_at": 5.0},
    {**limited().details["subscription_limit"], "reset_source": ""},
    {**limited(None).details["subscription_limit"], "reset_source": "cli-epoch"},
    {**limited().details["subscription_limit"], "evidence": "result.api_error"},
], ids=["none", "empty", "extra", "text-reset", "bool-reset", "tiny-reset", "no-source", "source-without-reset",
        "evidence"])
def test_a_malformed_limit_detail_is_not_a_limit(data: Any) -> None:
    assert SubscriptionLimit.from_dict(data) is None
    assert limit_of(ReviewResult("failed", error="x", details={"subscription_limit": data})) is None


def test_the_retry_rule_is_shared_with_the_task_policy() -> None:
    assert retry_at(2000.0, 1000.0, interval_seconds=900, horizon_seconds=7200, margin_seconds=60) == (2060.0, True)
    assert retry_at(None, 1000.0, interval_seconds=900, horizon_seconds=7200) == (1900.0, False)
    assert retry_at(999.0, 1000.0, interval_seconds=900, horizon_seconds=7200) == (1900.0, False)   # in the past
    assert retry_at(9000.0, 1000.0, interval_seconds=900, horizon_seconds=7200) == (1900.0, False)  # too far away
    worker = default_config().worker  # the W4 task policy decides with it (Issue #102: with the same 60 s margin)
    task = Task(id="t-1", feature_id="f", role="backend", title="t", state=TaskState.FAILED)
    for reported, expected in ((T0 + 3600, T0 + 3660), (None, T0 + worker.subscription_recheck_interval_seconds),
                               (T0 + 8 * 86400, T0 + worker.subscription_recheck_interval_seconds)):
        rec = review_worker_scheduling(task)
        apply_outcome(rec, task, Outcome(SUBSCRIPTION, "limit", retry_at=reported), worker, T0, 1)
        assert rec.next_attempt_at == expected


def review_worker_scheduling(task: Task):
    from feature_coordinator.autonomy import Scheduling  # pylint: disable=import-outside-toplevel
    return Scheduling(id=task.id, feature_id=task.feature_id)


def test_the_review_never_rechecks_more_often_than_the_floor() -> None:
    config = recovery(worker={"subscription_recheck_interval_seconds": 1})
    wait, problem = plan_wait({"subscription_wait": None}, SubscriptionLimit(NOTICE), T0, config)
    assert not problem and wait["until_epoch"] == T0 + MIN_RECHECK_SECONDS and wait["reliable"] is False


# -- 2. the reviewer: the limit is a detail of a FAILED run, after every rule check ---------------------------------

def reviewer_for(config: Any, events: list[dict[str, Any]], *, exit_code: int = 1) -> ClaudeCodeReviewer:
    def fake_run(_argv: Any, *, stdout_path: Path, **_kwargs: Any) -> Supervision:
        stdout_path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        return Supervision("exited", exit_code, 0.7, 4242)
    return ClaudeCodeReviewer(config, probe=lambda _p: PROBE, auth_check=lambda *_a, **_k: LOGGED_IN, run=fake_run,
                              environ={"PATH": "/usr/bin", "HOME": "/home/op"}, clock=lambda: T0)


def reviewer_request(tmp_path: Path) -> ReviewRequest:
    return ReviewRequest(key="pr97-b1ee79dbf438-g1", prompt=f"Reviewed head: {'b' * 40}", schema=review_schema(30),
                         run_dir=tmp_path, timeout_seconds=600)


def test_the_reviewer_reports_pr97_as_a_failed_run_with_the_limit(tmp_path: Path) -> None:
    result = reviewer_for(review_config(), pr97_events()).review(reviewer_request(tmp_path))
    assert result.status == "failed" and result.error == f"Claude Code reported an error: {NOTICE}"
    limit = limit_of(result)
    assert limit is not None and limit.reset_at == RESET and result.details["exit_code"] == 1
    assert RESULT_STATUSES == ("ok", "unavailable", "cancelled", "timeout", "failed", "refused")  # M4 unchanged


def test_a_rule_violation_is_refused_even_when_a_limit_is_reported(tmp_path: Path) -> None:
    events = pr97_events()
    events[0] = {**INIT, "tools": ["StructuredOutput", "Bash"]}
    result = reviewer_for(review_config(), events).review(reviewer_request(tmp_path))
    assert result.status == "refused" and "subscription_limit" not in result.details
    events[0] = {**INIT, "apiKeySource": "ANTHROPIC_API_KEY"}  # never a paid API key, limit or not
    result = reviewer_for(review_config(), events).review(reviewer_request(tmp_path / "2"))
    assert result.status == "refused" and "API key" in result.error


def test_an_authentication_failure_is_not_a_limit(tmp_path: Path) -> None:
    text = "Invalid API key · Please run /login"
    events = [INIT, {"type": "result", "subtype": "success", "is_error": True, "result": text,
                     "api_error": "authentication_error", "api_error_status": 401}]
    result = reviewer_for(review_config(), events).review(reviewer_request(tmp_path))
    assert result.status == "failed" and limit_of(result) is None


FAKE_LIMITED_CLAUDE = r'''#!{python}
import json, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.332 (Claude Code)")
elif args == ["--help"]:
    print(" ".join({flags!r}))
elif args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                      "subscriptionType": "max"}}))
else:
    sys.stdin.read()
    for event in {events!r}:
        print(json.dumps(event))
    sys.exit(1)
'''


def test_the_reviewer_process_records_pr97s_limit_end_to_end(state_dir: Path, tmp_path: Path) -> None:
    """`github review exec` with a fake `claude` that answers exactly like PR #97's run."""
    from feature_coordinator.launchers import REQUIRED_FLAGS  # pylint: disable=import-outside-toplevel
    from feature_coordinator.providers import ProviderKind  # pylint: disable=import-outside-toplevel
    cli = tmp_path / "bin" / "claude-fake"
    cli.parent.mkdir()
    cli.write_text(FAKE_LIMITED_CLAUDE.format(python=sys.executable, events=pr97_events(),
                                              flags=list(REQUIRED_FLAGS[ProviderKind.CLAUDE_CODE])), encoding="utf-8")
    cli.chmod(0o755)
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    data["github"]["intake"]["enabled"] = data["github"]["publish"]["enabled"] = True
    data["github"]["review"].update(enabled=True, subscription_recovery=True)
    data["providers"]["claude"]["executable"] = str(cli)
    config = tmp_path / "project.yaml"
    config.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    run_dir = request_dir(state_dir, tag="review-pr97")
    env = {**process_environment("review-pr97"), "PYTHONPATH": str(REPO_ROOT)}
    proc = subprocess.run([sys.executable, "-m", "feature_coordinator", "--repo", str(REPO_ROOT), "--state-dir",
                           str(state_dir), "--project-config", str(config), "github", "review", "exec", str(run_dir)],
                          env=env, cwd=REPO_ROOT, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(result_path(run_dir).read_text(encoding="utf-8"))
    assert data["status"] == "failed" and NOTICE in data["error"]
    result = load_result("pr2-aaaaaaaaaaaa-g1", {"attempt": 1, "tag": "review-pr97", "run_dir": str(run_dir)})
    limit = limit_of(result)  # type: ignore[arg-type]
    assert limit is not None and (limit.reset_at, limit.limit_type) == (RESET, "five_hour")


# -- 3. R1 in the foreground: the same entry waits, no attempt is used, nothing bypasses the cooldown ----------------

def test_pr97_in_the_foreground_waits_then_resumes_the_same_review(frig: PubRig) -> None:  # pylint: disable=too-many-locals
    _number, _task_id, feature_id, pr = draft_open(frig)
    first = review(frig, feature_id, FakeReviewer(limited()), clock=lambda: T0)
    entry = current(frig, feature_id)
    assert first.status == "waiting-subscription" and not first.attention and "no attempt was used" in first.deferred[0]
    assert (entry["status"], entry["attempts"], entry["outcome"], entry["running"]) == ("pending", 0, None, None)
    wait = entry["subscription_wait"]
    assert (wait["until_epoch"], wait["reliable"], wait["notices"], wait["resumed_at"]) == (RESET + 60, True, 1, None)
    assert (wait["provider"], wait["model"], wait["message"]) == ("claude", "opus", NOTICE)
    assert [a["status"] for a in entry["attempt_log"]] == ["subscription-limit"]
    assert entry["attempt_log"][0]["subscription_limit"]["reset_at"] == RESET
    flag = cooldown(frig.store, T0)
    assert flag is not None and (flag["feature"], flag["review"]) == (feature_id, entry["key"])
    assert not pr_comments(frig, pr)
    early = FakeReviewer(ok("pass"))
    again = review(frig, feature_id, early, clock=lambda: RESET + 59)  # a foreground run never bypasses the wait
    assert again.status == "waiting-subscription" and not early.requests and again.reviewer_runs == 0
    assert current(frig, feature_id)["attempts"] == 0
    late = FakeReviewer(ok("pass"))
    done = review(frig, feature_id, late, clock=lambda: RESET + 61)
    resumed = current(frig, feature_id)
    assert done.outcome == "PASS" and len(late.requests) == 1
    assert (resumed["key"], resumed["generation"], resumed["binding"]) == (entry["key"], 1, entry["binding"])
    assert resumed["attempts"] == 1 and resumed["subscription_wait"]["resumed_at"]
    assert [a["status"] for a in resumed["attempt_log"]] == ["subscription-limit", "ok"]
    assert len(load_review(frig.store, feature_id).entries) == 1 and len(pr_comments(frig, pr)) == 1  # type: ignore[union-attr]
    assert "Independent AI review: PASS" in pr_comments(frig, pr)[0]
    assert [e["kind"] for e in frig.store.events() if "subscription" in e["kind"]] == [
        "review-subscription-wait", "review-subscription-resumed"]


def test_a_retry_during_the_cooldown_does_not_bypass_it(frig: PubRig) -> None:
    _number, _task_id, feature_id, pr = draft_open(frig)
    review(frig, feature_id, FakeReviewer(limited()), clock=lambda: T0)
    fake = FakeReviewer(ok("pass"))
    report = review(frig, feature_id, fake, clock=lambda: T0 + 10, retry={"by": "operator", "reason": "reset?"})
    record = load_review(frig.store, feature_id)
    assert report.status == "waiting-subscription" and not fake.requests
    assert [(e["generation"], e["status"]) for e in record.entries] == [(1, "invalidated"), (2, "pending")]  # type: ignore[union-attr]
    late = FakeReviewer(ok("pass"))
    assert review(frig, feature_id, late, clock=lambda: RESET + 61).outcome == "PASS" and len(late.requests) == 1
    assert current(frig, feature_id)["generation"] == 2 and len(pr_comments(frig, pr)) == 1


def test_with_recovery_off_the_limit_uses_the_attempt_and_names_the_real_error(repo: Path, state_dir: Path,
                                                                               github_origin: Path) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=review_config())  # subscription_recovery: false (default)
    _number, _task_id, feature_id, pr = draft_open(rig)
    report = review(rig, feature_id, FakeReviewer(limited()), clock=lambda: T0)
    entry = current(rig, feature_id)
    assert report.outcome == "ERROR" and entry["attempts"] == 1 and NOTICE in entry["reason"]
    assert "interrupted" not in entry["reason"] and entry["subscription_wait"] is None
    assert entry["attempt_log"][0]["status"] == "failed" and entry["attempt_log"][0]["subscription_limit"]
    assert cooldown(rig.store, T0) is None and len(pr_comments(rig, pr)) == 1


def test_repeated_limits_are_bounded_by_the_recheck_budget(repo: Path, state_dir: Path, github_origin: Path) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery(subscription_max_rechecks=2))
    _number, _task_id, feature_id, pr = draft_open(rig)
    now = T0
    for notice in (1, 2):
        report = review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda n=now: n)
        wait = current(rig, feature_id)["subscription_wait"]
        assert report.status == "waiting-subscription" and wait["notices"] == notice and wait["reliable"] is False
        assert wait["until_epoch"] == now + 900  # no reliable reset: the conservative recheck interval
        now = wait["until_epoch"] + 1
    report = review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: now)
    entry = current(rig, feature_id)
    assert report.outcome == "ERROR" and "still exhausted after 2 recheck(s)" in entry["reason"]
    assert "github.review.subscription_max_rechecks 2" in entry["reason"]
    assert entry["attempts"] == 0 and [a["status"] for a in entry["attempt_log"]] == ["subscription-limit"] * 3
    assert "github review retry" in entry["reason"] and len(pr_comments(rig, pr)) == 1


def test_the_wait_is_bounded_by_the_maximum_waiting_time(repo: Path, state_dir: Path, github_origin: Path) -> None:
    config = recovery(worker={"subscription_recheck_interval_seconds": 1800}, subscription_max_wait_seconds=3600)
    rig = PubRig(repo, state_dir, github_origin, config=config)
    _number, _task_id, feature_id, _pr = draft_open(rig)
    review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: T0)
    review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: T0 + 1800)  # due exactly now
    assert current(rig, feature_id)["subscription_wait"]["until_epoch"] == T0 + 3600  # 3600 s after the first: ok
    report = review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: T0 + 3600)
    assert report.outcome == "ERROR" and "beyond the review's maximum wait" in current(rig, feature_id)["reason"]
    far = recovery(subscription_max_wait_seconds=86400)  # a reported reset beyond the maximum is not relied on
    wait, problem = plan_wait({}, SubscriptionLimit(NOTICE, "seven_day", T0 + 3 * 86400, "cli-epoch"), T0, far)
    assert not problem and wait["reliable"] is False and wait["until_epoch"] == T0 + 900


def test_without_a_reliable_reset_the_default_budget_waits_nine_hours() -> None:
    """36 rechecks x the 900 s interval: longer than a 5-hour window, still bounded; the task budget is separate."""
    config = recovery()
    assert (config.github.review.subscription_max_rechecks, config.worker.subscription_max_rechecks) == (36, 36)
    entry: dict[str, Any] = {"subscription_wait": None}
    now, problem, checks = T0, "", []
    while not problem:
        wait, problem = plan_wait(entry, SubscriptionLimit(NOTICE), now, config)
        entry, now = {"subscription_wait": wait}, wait["until_epoch"]
        checks.append(wait["last_at"])
    assert len(checks) == 37 and wait["notices"] == 37 and wait["last_at"] == iso(T0 + 9 * 3600)
    assert "still exhausted after 36 recheck(s)" in problem and "subscription_max_rechecks 36" in problem
    tighter = recovery(worker={"subscription_max_rechecks": 1})  # the task policy's budget does not bound reviews
    assert not plan_wait({"subscription_wait": {"since_epoch": T0, "notices": 20}}, SubscriptionLimit(NOTICE),
                         T0 + 20 * 900, tighter)[1]


@pytest.mark.parametrize("reliable", [False, True], ids=["conservative-rechecks", "reported-reset"])
def test_a_limit_that_resets_after_more_than_five_hours_resumes_the_review(repo: Path, state_dir: Path,
                                                                            github_origin: Path,
                                                                            reliable: bool) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery())  # the default budgets
    _number, _task_id, feature_id, pr = draft_open(rig)
    reset = T0 + 5 * 3600 + 1800  # 5.5 h after the first notice
    now = T0
    while now < reset:
        report = review(rig, feature_id, FakeReviewer(limited(reset if reliable else None)), clock=lambda n=now: n)
        assert report.status == "waiting-subscription" and not report.attention
        now = current(rig, feature_id)["subscription_wait"]["until_epoch"]
    wait = current(rig, feature_id)["subscription_wait"]
    assert wait["notices"] == (1 if reliable else 22)  # 22 x 900 s = 5.5 h and wait["reliable"] is reliable
    late = FakeReviewer(ok("pass"))
    assert review(rig, feature_id, late, clock=lambda: now).outcome == "PASS" and len(late.requests) == 1
    entry = current(rig, feature_id)
    assert entry["attempts"] == 1 and entry["generation"] == 1 and len(pr_comments(rig, pr)) == 1
    assert entry["attempt_log"][-1]["status"] == "ok" and entry["subscription_wait"]["resumed_at"]


def test_invalid_output_still_uses_the_ordinary_attempt_budget(repo: Path, state_dir: Path,
                                                               github_origin: Path) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery(max_attempts=2))
    _number, _task_id, feature_id, _pr = draft_open(rig)
    review(rig, feature_id, FakeReviewer(limited()), clock=lambda: T0)
    report = review(rig, feature_id, FakeReviewer(invalid, invalid), clock=lambda: RESET + 61)
    entry = current(rig, feature_id)
    assert report.outcome == "ERROR" and "no valid review in 2 attempt(s)" in entry["reason"]
    assert entry["attempts"] == 2 and [a["status"] for a in entry["attempt_log"]] == [
        "subscription-limit", "invalid", "invalid"]


def test_a_withdrawn_approval_or_a_moved_head_prevents_the_resumption(frig: PubRig) -> None:
    number, _task_id, feature_id, pr = draft_open(frig)
    review(frig, feature_id, FakeReviewer(limited()), clock=lambda: T0)
    outside(frig, number, body=BODY + "\nAlso export images.")  # the approved Issue changed while it waited
    fake = FakeReviewer(ok("pass"))
    report = review(frig, feature_id, fake, clock=lambda: RESET + 61)
    assert report.outcome == "ERROR" and not fake.requests
    assert "the approval no longer holds" in current(frig, feature_id)["reason"]
    assert len(pr_comments(frig, pr)) == 1


def test_a_moved_pr_head_invalidates_the_waiting_review(frig: PubRig) -> None:
    _number, _task_id, feature_id, pr = draft_open(frig)
    review(frig, feature_id, FakeReviewer(limited()), clock=lambda: T0)
    frig.tracker.update_pull_request(pr, head_sha="f" * 40)  # someone pushed to the PR on GitHub
    fake = FakeReviewer(ok("pass"))
    report = review(frig, feature_id, fake, clock=lambda: RESET + 61)
    entry = current(frig, feature_id)
    assert not fake.requests and entry["status"] == "invalidated" and "is not reviewed" in report.attention[0]
    assert not pr_comments(frig, pr)  # nothing was published, so no notice either


def test_a_newly_verified_head_supersedes_the_waiting_review(frig: PubRig) -> None:
    _number, _task_id, feature_id, _pr = draft_open(frig)
    review(frig, feature_id, FakeReviewer(limited()), clock=lambda: T0)
    with frig.store.transaction():  # revalidate.py's call when a person's push became the verified head
        key = invalidate_superseded(frig.store, feature_id, "c" * 40, "a new head was verified")
    entry = current(frig, feature_id)
    assert key == entry["key"] and entry["status"] == "invalidated" and entry["subscription_wait"]["notices"] == 1
    assert review_view(frig.store)[0]["category"] == "invalidated"


def test_a_resumed_request_changes_review_is_repaired(repo: Path, state_dir: Path, github_origin: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("feature_coordinator.review_worker.reviewer_available", lambda _config: "")
    rig = PubRig(repo, state_dir, github_origin, config=recovery(repair_config()))
    _number, _task_id, feature_id, pr = draft_open(rig)
    review(rig, feature_id, FakeReviewer(limited()), clock=lambda: RESET - 3600)
    review(rig, feature_id, FakeReviewer(ok("request_changes", finding("major"))), clock=lambda: RESET + 61)
    assert current(rig, feature_id)["outcome"] == "REQUEST_CHANGES" and len(pr_comments(rig, pr)) == 1
    assert RepairStep(rig.coord).poll().events and len(repair_attempts(rig, feature_id)) == 1


def test_existing_records_and_results_still_load(frig: PubRig, capsys: pytest.CaptureFixture[str]) -> None:
    _number, _task_id, feature_id, _pr = draft_open(frig)
    review(frig, feature_id, FakeReviewer(ok("pass")), clock=lambda: T0)
    with frig.store.transaction():  # a record written before W4.8.2: no `subscription_wait` in its entries
        record = load_review(frig.store, feature_id)
        assert record is not None
        for entry in record.entries:
            entry.pop("subscription_wait")
        frig.store.save_record("review", record)
    assert review_view(frig.store)[0]["category"] == "complete" and review_view(frig.store)[0]["subscription"] is None
    assert cli_main(["--state-dir", str(frig.store.root), "github", "review", "show", feature_id]) == 0
    assert "subscription:" not in capsys.readouterr().out
    assert review(frig, feature_id, FakeReviewer(), clock=lambda: T0 + 5).status == "unchanged"
    assert limit_of(ReviewResult("failed", error="Claude Code exited with 1", details={"exit_code": 1})) is None


# -- 4. the Worker: the review step waits without a request, resumes the SAME review after the reset ----------------

@pytest.mark.parametrize(("mode", "outcome"), [("pass", "PASS"), ("notes", "PASS_WITH_NOTES"),
                                               ("changes", "REQUEST_CHANGES")])
def test_pr97_in_the_worker_waits_then_resumes_automatically(srig: PubRig, launcher: Launcher, mode: str,  # pylint: disable=too-many-locals
                                                             outcome: str) -> None:
    _number, _task_id, feature_id, pr = draft_open(srig)
    head = srig.candidate(feature_id).head_sha
    launcher.modes = [f"limit:{int(RESET)}", mode]
    assert step(srig, launcher, clock=lambda: T0).poll().started == [feature_id]
    launcher.wait()
    collected = step(srig, launcher, clock=lambda: T0 + 5).poll()
    entry = current(srig, feature_id)
    key = entry["key"]
    assert (entry["status"], entry["attempts"], entry["outcome"]) == ("pending", 0, None)
    kind, why = collected.service_state()  # type: ignore[misc]
    assert kind == "WAITING" and "waits for the Claude Code subscription until 2026-11-29T08:51:00Z" in why
    rows = review_view(srig.store)
    row = rows[0]
    assert len(rows) == 1 and (row["category"], row["attempts"], row["subscription"]["until_epoch"]) == (
        "waiting-subscription", 0, RESET + 60)
    with github_requests(srig) as calls:  # before the reset: no GitHub request, no process, nothing logged
        quiet = step(srig, launcher, clock=lambda: RESET + 59).poll()
    assert not calls and not quiet.started and not quiet.lines() and len(launcher.calls) == 1
    restarted = step(srig, launcher, clock=lambda: RESET + 61, config=srig.config).poll()  # a fresh coordinator
    entry = current(srig, feature_id)
    assert restarted.started == [feature_id] and len(launcher.calls) == 2
    assert (entry["key"], entry["generation"], entry["attempts"], entry["status"]) == (key, 1, 1, "running")
    assert entry["binding"]["head_sha"] == head and entry["binding"]["reviewer"]["model"] == "opus"
    launcher.wait()
    step(srig, launcher, clock=lambda: RESET + 70).poll()
    entry = current(srig, feature_id)
    assert entry["outcome"] == outcome and entry["attempts"] == 1 and entry["key"] == key
    (comment,) = pr_comments(srig, pr)
    assert f"Independent AI review: {outcome}" in comment and head in comment
    assert [a["status"] for a in entry["attempt_log"]] == ["subscription-limit", "ok"]
    assert kinds(srig) == ["review-started", "review-process-starting", "review-process-started",
                           "review-subscription-wait", "review-subscription-resumed", "review-process-starting",
                           "review-process-started", "review-attempt", "review-completed", "review-comment-posted"]


def test_without_recovery_the_worker_errors_at_once_with_the_real_notice(repo: Path, state_dir: Path,
                                                                         github_origin: Path,
                                                                         launcher: Launcher) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=worker_config())  # the deployed default: recovery off
    _number, _task_id, feature_id, pr = draft_open(rig)
    launcher.modes = [f"limit:{int(RESET)}"]
    step(rig, launcher, clock=lambda: T0).poll()
    launcher.wait()
    report = step(rig, launcher, clock=lambda: T0 + 5).poll()  # the SAME step completes it (no "interrupted" reason)
    entry = current(rig, feature_id)
    assert entry["outcome"] == "ERROR" and NOTICE in entry["reason"] and "interrupted" not in entry["reason"]
    assert entry["attempts"] == 1 and report.service_state()[0] == "NEEDS_ATTENTION"  # type: ignore[index]
    assert len(pr_comments(rig, pr)) == 1 and len(launcher.calls) == 1


def test_repeated_limits_in_the_worker_end_in_operator_attention(repo: Path, state_dir: Path, github_origin: Path,
                                                                 launcher: Launcher) -> None:
    rig = PubRig(repo, state_dir, github_origin,
                 config=recovery(worker_config(), subscription_max_rechecks=1))
    _number, _task_id, feature_id, pr = draft_open(rig)
    launcher.modes = [f"limit:{int(RESET)}", f"limit:{int(RESET) + 3600}", "pass"]
    step(rig, launcher, clock=lambda: T0).poll()
    launcher.wait()
    step(rig, launcher, clock=lambda: T0 + 5).poll()
    assert step(rig, launcher, clock=lambda: RESET + 61).poll().started == [feature_id]
    launcher.wait()
    final = step(rig, launcher, clock=lambda: RESET + 70).poll()
    entry = current(rig, feature_id)
    assert entry["outcome"] == "ERROR" and "still exhausted after 1 recheck(s)" in entry["reason"]
    assert entry["attempts"] == 0 and final.service_state()[0] == "NEEDS_ATTENTION"  # type: ignore[index]
    for later in (RESET + 7200, RESET + 86400):  # no further request, ever: an operator decides
        step(rig, launcher, clock=lambda n=later: n).poll()
    assert len(launcher.calls) == 2 and len(pr_comments(rig, pr)) == 1


def test_a_moved_head_or_a_withdrawn_approval_stops_the_worker_from_resuming(srig: PubRig, launcher: Launcher) -> None:
    number, _task_id, feature_id, pr = draft_open(srig)
    launcher.modes = [f"limit:{int(RESET)}"]
    step(srig, launcher, clock=lambda: T0).poll()
    launcher.wait()
    step(srig, launcher, clock=lambda: T0 + 5).poll()
    outside(srig, number, body=BODY + "\nAlso export images.")
    step(srig, launcher, clock=lambda: RESET + 61).poll()
    entry = current(srig, feature_id)
    assert entry["outcome"] == "ERROR" and "the approval no longer holds" in entry["reason"]
    assert len(launcher.calls) == 1 and len(pr_comments(srig, pr)) == 1


def test_pause_and_cancellation_remain_effective_for_a_resumed_review(srig: PubRig, launcher: Launcher) -> None:
    _number, _task_id, feature_id, pr = draft_open(srig)
    launcher.modes = [f"limit:{int(RESET)}", "hang", "pass"]
    step(srig, launcher, clock=lambda: T0).poll()
    launcher.wait()
    step(srig, launcher, clock=lambda: T0 + 5).poll()
    write_control(srig.store, pause=True, pause_reason="deploy")
    assert clock_service_cycle(srig, launcher) == "PAUSED" and len(launcher.calls) == 1  # no step while paused
    write_control(srig.store, pause=False, pause_reason=None)
    assert step(srig, launcher, clock=lambda: RESET + 61).poll().started == [feature_id]
    running_until(srig, feature_id, fake_started)
    write_control(srig.store, pause=True, pause_reason="deploy")  # the resumed reviewer is cancelled
    launcher.handles[1].wait(timeout=30)
    write_control(srig.store, pause=False, pause_reason=None)
    step(srig, launcher, clock=lambda: RESET + 62).poll()  # collected (given back), started again
    launcher.wait()
    step(srig, launcher, clock=lambda: RESET + 70).poll()
    entry = current(srig, feature_id)
    assert entry["outcome"] == "PASS" and entry["attempts"] == 1 and len(launcher.calls) == 3
    assert [a["status"] for a in entry["attempt_log"]] == ["subscription-limit", "cancelled", "ok"]
    assert len(pr_comments(srig, pr)) == 1


def test_the_entry_keeps_waiting_even_without_the_coordinator_wide_flag(srig: PubRig, launcher: Launcher) -> None:
    _number, _task_id, feature_id, _pr = draft_open(srig)
    launcher.modes = [f"limit:{int(RESET)}", "pass"]
    step(srig, launcher, clock=lambda: T0).poll()
    launcher.wait()
    step(srig, launcher, clock=lambda: T0 + 5).poll()
    with srig.store.transaction():  # the flag is gone (removed by hand): the entry's own wait still holds
        srig.store.set_flag(COOLDOWN_FLAG, None)
    with github_requests(srig) as calls:
        held = step(srig, launcher, clock=lambda: RESET + 59).poll()
    assert not calls and not held.started and len(launcher.calls) == 1
    foreground = FakeReviewer(ok("pass"))
    assert review(srig, feature_id, foreground, clock=lambda: RESET + 59).status == "waiting-subscription"
    assert not foreground.requests
    assert step(srig, launcher, clock=lambda: RESET + 61).poll().started == [feature_id]


def test_the_coordinator_wide_cooldown_holds_back_every_other_review(srig: PubRig, launcher: Launcher) -> None:
    _number, _task_id, feature_id, _pr = draft_open(srig)
    with srig.store.transaction():  # another review hit the limit a moment ago
        srig.store.set_flag(COOLDOWN_FLAG, {"until_epoch": T0 + 1000, "until": iso(T0 + 1000), "feature": "other",
                                            "review": "pr1-aaaaaaaaaaaa-g1", "message": NOTICE})
    with github_requests(srig) as calls:
        held = step(srig, launcher, clock=lambda: T0).poll()
    assert not held.started and not calls and not launcher.calls and load_review(srig.store, feature_id) is None
    assert step(srig, launcher, clock=lambda: T0 + 1001).poll().started == [feature_id]


def test_an_unavailable_reviewer_is_not_a_subscription_wait(srig: PubRig, launcher: Launcher) -> None:
    _number, _task_id, feature_id, _pr = draft_open(srig)
    step(srig, launcher, preflight="Claude Code is not logged in", clock=lambda: T0).poll()
    entry = current(srig, feature_id)
    assert entry["unavailable_since"] and entry["subscription_wait"] is None and cooldown(srig.store, T0) is None
    assert review_view(srig.store)[0]["category"] == "reviewer-unavailable" and not launcher.calls


def test_status_waiting_attention_and_show_report_the_wait(srig: PubRig, launcher: Launcher,  # pylint: disable=too-many-locals
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    _number, _task_id, feature_id, pr = draft_open(srig)
    now = time.time()  # the commands read the real clock: the reset lies two hours ahead of it
    reset = int(now) + 7200
    launcher.modes = [f"limit:{reset}"]
    step(srig, launcher, clock=lambda: now).poll()
    launcher.wait()
    step(srig, launcher, clock=lambda: now + 1).poll()
    record = new_service_record()  # a live, responsive service (this process stands in for it)
    record.identity, record.state, record.heartbeat_at = ProcessIdentity.current().to_dict(), "WAITING", iso(now)
    record.reason = "the AI review waits for the Claude Code subscription"
    with srig.store.transaction():
        srig.store.save_record("service", record)
    health = health_report(srig.store, srig.config, time.time())
    assert health["healthy"] is True and health["reviews"][0]["category"] == "waiting-subscription"
    state = ["--state-dir", str(srig.store.root)]
    until = iso(reset + 60)
    assert cli_main([*state, "worker", "status"]) == 0
    out = capsys.readouterr().out
    assert f"review {feature_id}: waiting-subscription" in out and f"until {until}" in out
    assert "attempts 0" in out and "reviewer claude/opus" in out and "reviewer subscription cooldown until" in out
    assert cli_main([*state, "worker", "waiting"]) == 0
    assert f"waits for the Claude Code subscription until {until}" in capsys.readouterr().out
    assert cli_main([*state, "worker", "attention"]) == 0
    assert "nothing needs attention" in capsys.readouterr().out
    assert cli_main([*state, "github", "review", "show", feature_id]) == 0
    out = capsys.readouterr().out
    assert "subscription: WAITING_SUBSCRIPTION" in out and NOTICE in out and "attempts 0" in out
    assert "attempt 1: subscription-limit" in out and f"PR #{pr}" in out


def test_a_restarted_service_keeps_waiting_and_resumes_after_the_reset(srig: PubRig, launcher: Launcher,  # pylint: disable=too-many-locals
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The real WorkerService (real time for the review step): it waits, is restarted, stays paused across the reset,
    then resumes the same review by itself — no `github review retry`."""
    monkeypatch.setattr(review_worker, "reviewer_available", lambda _config: "")
    monkeypatch.setattr("feature_coordinator.subscription_limit.RESET_MARGIN_SECONDS", 0)  # the shared schedule
    _number, _task_id, feature_id, pr = draft_open(srig)
    reset = int(time.time()) + 4
    launcher.modes = [f"limit:{reset}", "pass"]
    states: list[tuple[str, str]] = []

    def waiting(svc: Any) -> bool:
        record = load_review(srig.store, feature_id)
        entry = record.entry(record.current) if record else None
        states.append((svc.record.state, svc.record.reason))
        return bool(entry and entry.get("subscription_wait")) and svc.record.state == "WAITING"
    assert service(srig, launcher, Clock(), until=waiting).run() == 0
    entry = current(srig, feature_id)
    key = entry["key"]
    assert entry["attempts"] == 0 and len(launcher.calls) == 1
    assert states[-1][0] == "WAITING" and "waits for the Claude Code subscription" in states[-1][1]
    write_control(srig.store, pause=True, pause_reason="deploy")
    time.sleep(max(reset - time.time(), 0) + 0.5)
    assert clock_service_cycle(srig, launcher) == "PAUSED" and len(launcher.calls) == 1
    write_control(srig.store, pause=False, pause_reason=None)

    def posted(_svc: Any) -> bool:
        return (current(srig, feature_id).get("comment") or {}).get("status") == "posted"
    assert service(srig, launcher, Clock(), until=posted).run() == 0  # a new service instance: a restart
    entry = current(srig, feature_id)
    assert (entry["key"], entry["outcome"], entry["attempts"], len(launcher.calls)) == (key, "PASS", 1, 2)
    assert epoch(entry["subscription_wait"]["resumed_at"]) >= reset and len(pr_comments(srig, pr)) == 1


# -- 5. configuration ------------------------------------------------------------------------------------------------

def test_recovery_is_off_by_default_and_documented() -> None:
    review = default_config().github.review
    assert (review.subscription_recovery, review.subscription_max_wait_seconds,
            review.subscription_max_rechecks) == (False, 604800, 36)
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))["github"]["review"]
    assert (data["subscription_recovery"], data["subscription_max_wait_seconds"],
            data["subscription_max_rechecks"]) == (False, 604800, 36)
    assert default_config().worker.subscription_max_rechecks == 36  # Issue #102: the task policy's own budget
    assert recovery().github.review.subscription_recovery is True


@pytest.mark.parametrize(("change", "message"), [
    ({"subscription_max_wait_seconds": 100}, "subscription_max_wait_seconds must be 3600..691200"),
    ({"subscription_max_wait_seconds": 10 * 86400}, "subscription_max_wait_seconds must be 3600..691200"),
    ({"subscription_recovery": "yes"}, "subscription_recovery must be true or false"),
    ({"subscription_max_rechecks": 0}, "subscription_max_rechecks must be 1..200"),
    ({"subscription_max_rechecks": 201}, "subscription_max_rechecks must be 1..200"),
    ({"subscription_wait": True}, "unknown github.review keys"),
])
def test_the_recovery_configuration_is_validated(change: dict[str, Any], message: str) -> None:
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    data["github"]["review"].update(change)
    with pytest.raises(ConfigError, match=message):
        config_from_mapping(data)


def test_recovery_needs_the_workers_subscription_policy() -> None:
    assert review_subscription.recovery_enabled(recovery()) is True
    assert review_subscription.recovery_enabled(recovery(worker={"subscription_enabled": False})) is False
    assert review_subscription.recovery_enabled(recovery(worker={"retry_enabled": False})) is False
    assert review_subscription.recovery_enabled(review_config()) is False
