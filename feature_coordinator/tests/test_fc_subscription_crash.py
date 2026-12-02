"""W4.8.2 crash consistency (PR #98 review): an interrupted subscription-limit transition never lets a reviewer
request through before the cooldown expires, and an exhausted recovery budget stays exhausted across a restart.

Deterministic fault injection (ReviewRunner's `faults`, `SimulatedCrash`) at the two points the review named:

  * `crash-after-subscription-recorded` — the review record (the given-back attempt, the wait and, beyond the
    bounds, the terminal ERROR: ONE write) is saved, the coordinator-wide flag is not;
  * `crash-after-subscription-cooldown` — the record and the flag are saved; the audit events, the report and the
    ERROR comment are not.

A "restart" is a new runner / Worker step over the same state directory (nothing is carried in memory).
"""
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

from pathlib import Path

import pytest

from feature_coordinator.issue_sync import SimulatedCrash
from feature_coordinator.review_subscription import COOLDOWN_FLAG, cooldown

from test_fc_publish import PubRig, draft_open, github_origin, remote  # pylint: disable=unused-import
from test_fc_review import FakeReviewer, ok, pr_comments, review
from test_fc_review_worker import Launcher, current, github_requests, launcher, step, worker_config  # pylint: disable=unused-import
from test_fc_subscription_recovery import RESET, T0, limited, recovery

RECORDED, COOLED = "crash-after-subscription-recorded", "crash-after-subscription-cooldown"


def kinds_of(rig: PubRig) -> list[str]:
    return [e["kind"] for e in rig.store.events() if "subscription" in e["kind"]]


# -- 1. the record is saved, the flag is not ----------------------------------------------------------------------

def test_a_crash_before_the_flag_still_holds_the_review_that_hit_the_limit(repo: Path, state_dir: Path,
                                                                           github_origin: Path) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery())
    _number, _task_id, feature_id, pr = draft_open(rig)
    with pytest.raises(SimulatedCrash):
        review(rig, feature_id, FakeReviewer(limited()), clock=lambda: T0, faults=(f"{RECORDED}:{feature_id}",))
    entry = current(rig, feature_id)
    assert (entry["status"], entry["attempts"], entry["running"]) == ("pending", 0, None)
    assert entry["subscription_wait"]["until_epoch"] == RESET + 60 and rig.store.get_flag(COOLDOWN_FLAG) is None
    found = cooldown(rig.store, T0 + 10)  # read from the entry: the cooldown is not shortened by the crash
    assert found is not None and found["until_epoch"] == RESET + 60 and found["recovered"] is True
    early = FakeReviewer(ok("pass"))  # restart: a foreground run and a retry before the reset
    assert review(rig, feature_id, early, clock=lambda: T0 + 10).status == "waiting-subscription"
    assert review(rig, feature_id, early, clock=lambda: RESET + 59,
                  retry={"by": "operator", "reason": "now?"}).status == "waiting-subscription"
    assert not early.requests and rig.store.get_flag(COOLDOWN_FLAG)["until_epoch"] == RESET + 60  # restored
    assert kinds_of(rig) == ["review-subscription-reconciled"]  # the crash lost the wait event; the repair is logged
    late = FakeReviewer(ok("pass"))
    assert review(rig, feature_id, late, clock=lambda: RESET + 61).outcome == "PASS" and len(late.requests) == 1
    assert len(pr_comments(rig, pr)) == 1


def test_a_restarted_worker_holds_another_eligible_review_after_a_crash_before_the_flag(
        repo: Path, state_dir: Path, github_origin: Path, launcher: Launcher) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery(worker_config()))
    _n1, _t1, first, pr1 = draft_open(rig)
    launcher.modes = [f"limit:{int(RESET)}", "pass"]
    assert step(rig, launcher, clock=lambda: T0).poll().started == [first]
    launcher.wait()
    with pytest.raises(SimulatedCrash):  # the Worker collects the limit and crashes before the flag
        step(rig, launcher, clock=lambda: T0 + 5, faults=(f"{RECORDED}:{first}",)).poll()
    assert rig.store.get_flag(COOLDOWN_FLAG) is None and current(rig, first)["attempts"] == 0
    with github_requests(rig) as calls:
        held = step(rig, launcher, clock=lambda: T0 + 10).poll()  # the restarted service
    assert not held.started and not calls and len(launcher.calls) == 1
    assert rig.store.get_flag(COOLDOWN_FLAG)["until_epoch"] == RESET + 60  # reconciled before anything starts
    # another eligible review: an operator's retry supersedes the waiting entry with a new, pending generation
    # (the rig keeps one active feature per checkout); only the subscription's cooldown holds it now
    foreground = FakeReviewer(ok("pass"))
    retried = review(rig, first, foreground, clock=lambda: T0 + 20, retry={"by": "operator", "reason": "again"})
    assert retried.status == "waiting-subscription" and not foreground.requests
    fresh = current(rig, first)
    assert (fresh["generation"], fresh["status"], fresh["subscription_wait"]) == (2, "pending", None)
    with rig.store.transaction():  # even with the flag lost once more, the superseded entry's wait still holds
        rig.store.set_flag(COOLDOWN_FLAG, None)
    with github_requests(rig) as calls:
        assert not step(rig, launcher, clock=lambda: RESET + 59).poll().started
    assert not calls and len(launcher.calls) == 1 and not pr_comments(rig, pr1)
    assert step(rig, launcher, clock=lambda: RESET + 61).poll().started == [first]  # after the reset only
    assert len(launcher.calls) == 2


# -- 2. an exhausted budget: the terminal ERROR is in the same write as the wait ---------------------------------

@pytest.mark.parametrize("fault", [RECORDED, COOLED])
def test_an_exhausted_budget_stays_exhausted_after_a_crash(repo: Path, state_dir: Path, github_origin: Path,
                                                           fault: str) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery(subscription_max_rechecks=1))
    _number, _task_id, feature_id, pr = draft_open(rig)
    review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: T0)  # waits until T0 + 900
    with pytest.raises(SimulatedCrash):  # still exhausted at the last recheck: ERROR, then the crash
        review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: T0 + 900,
               faults=(f"{fault}:{feature_id}",))
    entry = current(rig, feature_id)
    assert (entry["status"], entry["outcome"], entry["attempts"]) == ("complete", "ERROR", 0)
    assert "still exhausted after 1 recheck(s)" in entry["reason"] and not pr_comments(rig, pr)
    flag = rig.store.get_flag(COOLDOWN_FLAG)  # the first notice's flag; the crash may have kept it from moving on
    assert flag is not None and flag["until_epoch"] == (T0 + 900 if fault == RECORDED else T0 + 1800)
    assert cooldown(rig.store, T0 + 1000)["until_epoch"] == T0 + 1800  # read from the entry either way
    after = FakeReviewer(ok("pass"))  # restart after the cooldown expired: the ERROR is published, nothing is asked
    report = review(rig, feature_id, after, clock=lambda: T0 + 1800 + 1)
    assert report.outcome == "ERROR" and not after.requests and report.reviewer_runs == 0
    for later in (T0 + 7200, T0 + 86400):  # idempotent: one comment, never another reviewer request
        review(rig, feature_id, after, clock=lambda n=later: n)
    comments = pr_comments(rig, pr)
    assert len(comments) == 1 and "ERROR" in comments[0] and not after.requests


def test_a_restarted_worker_publishes_an_exhausted_review_once_and_starts_no_reviewer(
        repo: Path, state_dir: Path, github_origin: Path, launcher: Launcher) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery(worker_config(), subscription_max_rechecks=1))
    _number, _task_id, feature_id, pr = draft_open(rig)
    launcher.modes = [f"limit:{int(RESET)}", f"limit:{int(RESET) + 3600}", "pass"]
    step(rig, launcher, clock=lambda: T0).poll()
    launcher.wait()
    step(rig, launcher, clock=lambda: T0 + 5).poll()
    assert step(rig, launcher, clock=lambda: RESET + 61).poll().started == [feature_id]
    launcher.wait()
    with pytest.raises(SimulatedCrash):  # the recheck still hits the limit: ERROR, flag until RESET + 3660, crash
        step(rig, launcher, clock=lambda: RESET + 70, faults=(f"{COOLED}:{feature_id}",)).poll()
    assert current(rig, feature_id)["outcome"] == "ERROR" and not pr_comments(rig, pr)
    assert rig.store.get_flag(COOLDOWN_FLAG)["until_epoch"] == RESET + 3660
    for later in (RESET + 3661, RESET + 7200, RESET + 86400):  # restarted after the cooldown expired
        step(rig, launcher, clock=lambda n=later: n).poll()
    assert len(launcher.calls) == 2 and len(pr_comments(rig, pr)) == 1
    assert current(rig, feature_id)["comment"]["status"] == "posted"


def test_the_terminal_error_comment_is_posted_once_after_a_crash_before_publication(repo: Path, state_dir: Path,
                                                                                    github_origin: Path) -> None:
    rig = PubRig(repo, state_dir, github_origin, config=recovery(subscription_max_rechecks=1))
    _number, _task_id, feature_id, pr = draft_open(rig)
    review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: T0)
    with pytest.raises(SimulatedCrash):  # recorded, events written, the comment not posted yet
        review(rig, feature_id, FakeReviewer(limited(None)), clock=lambda: T0 + 900,
               faults=(f"crash-after-review-recorded:{feature_id}",))
    assert kinds_of(rig) == ["review-subscription-wait", "review-subscription-resumed", "review-subscription-wait"]
    assert not pr_comments(rig, pr)
    again = FakeReviewer(ok("pass"))
    review(rig, feature_id, again, clock=lambda: T0 + 901)
    review(rig, feature_id, again, clock=lambda: T0 + 5000)
    assert len(pr_comments(rig, pr)) == 1 and not again.requests
