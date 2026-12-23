"""Issue #134, review of PR #135 (R4): the record of an attempt's processes when it cannot be written, is not complete or
cannot be read, and when the command that waits for the reviewer or stops it dies.

The fault of the first cases is real: the attempt's run directory takes no new file (mode 0555) from the moment its
reviewer has answered. Its command gets SIGTERM, is held before its first signal and is killed there with SIGKILL, as
the Worker does. The reviewer (`lingers:pass`: it has written a valid answer and does not end) lives, and nothing has
stopped it. Every wait is bounded; no model, no network, no production Worker."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import,too-many-arguments
# pylint: disable=too-many-positional-arguments,protected-access

from __future__ import annotations

import os
import signal
import time

import pytest

from feature_coordinator.errors import SimulatedCrash
from feature_coordinator.integration import abort_job

from fc_integration_rig import OPERATOR, github_origin, origin
from fc_integration_review_commands import commands
from fc_integration_worker_rig import wait_for
from test_fc_integration_review import launchers, of_kind, review, rrig, validated_job
from test_fc_integration_review_process import bounded_stop, children, within
from test_fc_integration_review_termination import RECORD, UNRESOLVED, ready, run_dir_of, runs_of, second_job, signals, \
    with_grace
from test_fc_integration_validate import key, rig, seeded, tracker


def left_alone(rig, launchers, commands, signals, writable, *, abort=False):
    """(job, its run directory) after its command was killed at its first signal; the reviewer lives."""
    job_id, test = validated_job(rig).job_id, os.getpid()
    marks = rig.state.parent / f"command-{job_id}"

    def at_the_first_signal():
        if os.getpid() != test:                   # (in the command)
            (marks / "stopping").touch()
            time.sleep(600)
    signals.before = at_the_first_signal
    started = commands(job_id, launchers("lingers:pass"))
    wait_for(lambda: of_kind(rig, job_id, "review-attempt") and ready("lingers:pass", run_dir_of(rig, job_id)), 60)
    run_dir = run_dir_of(rig, job_id)
    if not writable:
        run_dir.chmod(0o555)
    if abort:
        abort_job(rig.jobs, job_id, "operator stops the review", actor=OPERATOR, apply=True)
    else:
        started.signal(signal.SIGTERM)
    started.until("stopping")
    started.signal(signal.SIGKILL)
    assert started.wait() == -signal.SIGKILL and len(started.reviewers()) == 1
    signals.before = lambda: None
    return job_id, run_dir, started


@pytest.mark.parametrize("abort", [False, True], ids=["cancelled", "aborted"])
@pytest.mark.parametrize("writable", [True, False], ids=["control", "not-recorded"])
def test_no_other_job_starts_a_reviewer_after_the_command_died(rrig, launchers, commands, signals, writable, abort):
    job_id, run_dir, first = left_alone(rrig, launchers, commands, signals, writable, abort=abort)
    other, launcher = second_job(rrig), launchers("pass")
    report = review(rrig, other, launcher, stop=within())
    alive = len(first.reviewers())
    assert (report.outcome, len(launcher.calls)) == (UNRESOLVED, 0), \
        f"{report.outcome}: {len(launcher.calls)} other reviewer started; {alive} reviewer of {job_id} still runs; " \
        f"record exists: {(run_dir / RECORD).exists()}"


@pytest.mark.parametrize("writable", [True, False], ids=["control", "not-recorded"])
def test_the_next_command_of_the_job_finishes_the_stop(rrig, launchers, commands, signals, writable):
    job_id, run_dir, first = left_alone(rrig, launchers, commands, signals, writable)
    run_dir.chmod(0o755)                          # the directory can be written again
    with_grace(rrig, 6)
    try:
        report = review(rrig, job_id, launchers("pass"), stop=within(), faults=("while-waiting",))
    except SimulatedCrash:
        pytest.fail("the next command waits for the reviewer as if no stop had begun: the stop was forgotten")
    assert report.outcome == "reviewed" and not first.reviewers() and runs_of(rrig, job_id) == [("ok", True)]


@pytest.mark.parametrize("writable", [True, False], ids=["control", "not-recorded"])
def test_no_other_job_starts_a_reviewer_while_the_stop_goes_on(rrig, launchers, commands, signals, writable):
    """The command lives and is in its stop; its signals are lost."""
    job_id, other, launcher, test = validated_job(rrig).job_id, second_job(rrig), launchers("pass"), os.getpid()
    marks = rrig.state.parent / f"command-{job_id}"
    signals.before = lambda: (marks / "stopping").touch() if os.getpid() != test else None
    signals.lost = None
    with_grace(rrig, 10)
    first = commands(job_id, launchers("lingers:pass"))
    signals.before, signals.lost = (lambda: None), set()        # (only what the command sends is lost)
    wait_for(lambda: of_kind(rrig, job_id, "review-attempt") and ready("lingers:pass", run_dir_of(rrig, job_id)), 60)
    if not writable:
        run_dir_of(rrig, job_id).chmod(0o555)
    first.signal(signal.SIGTERM)
    first.until("stopping")
    report = review(rrig, other, launcher, stop=within())
    assert not first.seen("report"), "script: the stop was over too early"
    assert (report.outcome, len(launcher.calls)) == (UNRESOLVED, 0), \
        f"{report.outcome}: {len(launcher.calls)} other reviewer started while {first.reviewers()} was being stopped"
