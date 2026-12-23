"""Issue #134, review of PR #135 (R6): no reviewer is admitted once a stop of any job is registered as unresolved.

Two commands for two jobs, each a process of its own (fc_integration_review_commands). One is held at a point of its
start; meanwhile the stop of the other one is not confirmed, is recorded, and its command ends."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import,too-many-arguments
# pylint: disable=too-many-positional-arguments,protected-access

from __future__ import annotations

import os
import signal

import pytest

from fc_integration_rig import github_origin, origin
from fc_integration_review_commands import commands
from fc_integration_worker_rig import wait_for
from test_fc_integration_review import launchers, of_kind, rrig, validated_job
from test_fc_integration_review_process import bounded_stop, children
from test_fc_integration_review_termination import UNRESOLVED, ready, record_of, run_dir_of, runs_of, second_job, signals
from test_fc_integration_validate import key, rig, seeded, tracker


@pytest.mark.parametrize("held", ["before-the-check", "after-attempt", "after-request"])
def test_no_reviewer_starts_after_another_job_recorded_an_unresolved_stop(rrig, launchers, commands, signals, held):
    """held: `after-attempt` between _begin and _launch, `after-request` right before the process starts. Control: the first
    command begins only when the record is there, so its check finds it."""
    first, second, test = validated_job(rrig).job_id, second_job(rrig), os.getpid()
    signals.lost = None                           # the second command cannot stop its reviewer: its signals are lost
    stopping = commands(second, launchers("lingers:pass"))
    signals.lost = set()                          # (only what that command sends)
    wait_for(lambda: of_kind(rrig, second, "review-attempt") and ready("lingers:pass", run_dir_of(rrig, second)), 60)
    starting = None
    if held != "before-the-check":
        starting = commands(first, launchers("slow:3"), hold=held)
        starting.until("held")
    stopping.signal(signal.SIGTERM)
    report = stopping.report()
    assert report["outcome"] == UNRESOLVED and record_of(run_dir_of(rrig, second))["state"] == "unconfirmed"
    left = stopping.reviewers()
    assert len(left) == 1 and os.getpid() == test
    if starting is None:
        starting = commands(first, launchers("slow:3"))
    else:
        starting.go()
    wait_for(lambda: starting.reviewers() or starting.seen("report") or starting.seen("error"), 60)
    both = (starting.reviewers(), stopping.reviewers())
    assert not both[0], f"the reviewer of {first} {both[0]} was started while {both[1]} of {second} runs and its " \
                        "unresolved stop is on record"
    assert starting.report()["outcome"] == UNRESOLVED
    assert runs_of(rrig, first) == ([] if held == "before-the-check" else [("not-started", False)])      # given back, and closed
