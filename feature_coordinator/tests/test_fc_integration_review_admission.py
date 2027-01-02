"""Issue #134, review of PR #135 (R6): no reviewer is admitted once a stop of any job is registered as unresolved.

Two commands for two jobs, each a process of its own (fc_integration_review_commands). One is held at a point of its
start; meanwhile the stop of the other one is not confirmed, is recorded, and its command ends."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import,too-many-arguments
# pylint: disable=too-many-positional-arguments,protected-access

from __future__ import annotations

import functools
import itertools
import os
import signal
import threading
import time
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from feature_coordinator import integration_review_process
from feature_coordinator.integration_review_process import Admission, Termination, is_watched, unresolved_stop

from fc_integration_rig import github_origin, origin
from fc_integration_review_commands import commands
from fc_integration_worker_rig import wait_for
from test_fc_integration_review import launchers, of_kind, review, reviewer, rrig, validated_job
from test_fc_integration_review_process import IGNORES_SIGTERM, SLEEPS, bounded_stop, children, tag, waiter, within
from test_fc_integration_review_termination import RECORD, UNRESOLVED, attempt_in, ready, record_of, run_dir_of, \
    runs_of, second_job, signals, with_grace
from test_fc_integration_validate import key, rig, seeded, tracker


@pytest.mark.parametrize("held", ["before-the-check", "after-attempt", "after-request"])
def test_no_reviewer_starts_after_another_job_recorded_an_unresolved_stop(rrig, launchers, commands, held):
    """held: `after-attempt` between _begin and _launch, `after-request` before the last look. Control: the first one
    begins only when the record is there, so its first check finds it."""
    first, second, test = validated_job(rrig).job_id, second_job(rrig), os.getpid()
    stopping = commands(second, launchers("lingers:pass"), lost=True)     # it cannot stop its reviewer
    stopping.reviewing(ready, "lingers:pass")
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
    assert runs_of(rrig, first) == ([] if held == "before-the-check" else [("not-started", False)])       # (given back)


# -- the point at which a reviewer is admitted ----------------------------------------------------------------------

def test_in_no_order_is_a_start_admitted_after_a_stop_was_registered(tag, children, tmp_path):
    """Every order of the steps of a start (begin, look, commit) and of a stop that did not get the lock (record, let
    go, revoke), with the real records, locks and token and a live process. Registered: after the last of its steps."""
    child, results = children(SLEEPS, tag=tag), {}
    for number, (order, recorded) in enumerate(itertools.product(itertools.combinations(range(6), 3), (True, False))):
        run_dir = tmp_path / str(number) / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
        run_dir.mkdir(parents=True)
        root, record = tmp_path / str(number), Termination(run_dir, "rva-0001", tag)
        record.add([child.pid])
        assert record.save("running") == "" and record.watch()
        jobs, start, seen = SimpleNamespace(store=SimpleNamespace(root=root)), Admission(root), {}
        starting = iter([start.begin, lambda jobs=jobs, seen=seen: seen.update(found=unresolved_stop(jobs)),
                         lambda start=start, seen=seen: seen.update(admitted=not seen["found"] and start.commit())])
        written = functools.partial(record.save, "stopping") if recorded else lambda: "it cannot be written"
        stopping = iter([written, record.unwatch, Admission(root).revoke])
        for step in range(6):
            next(stopping if step in order else starting)()
        start.lock.release()
        results[(order, recorded)] = "found" if seen["found"] else "admitted" if seen["admitted"] else "revoked"
        if order[-1] != 5:                        # registered before the start's last step
            assert not seen["admitted"], (order, recorded, seen)
        look = [step for step in range(6) if step not in order][1]
        assert bool(seen["found"]) is ((order[0] if recorded else order[1]) < look), (order, recorded, seen)
    assert set(results.values()) == {"found", "admitted", "revoked"}


@pytest.mark.parametrize("held", ["before-admission", "after-admission"])
def test_a_stop_that_could_not_wait_for_a_start_revokes_it_unless_it_is_admitted(rrig, launchers, commands, held):
    """The start is held after its last look, with the lock, for longer than the stop waits. Not admitted yet: it never
    is. Admitted: it is in flight, and its reviewer starts."""
    with_grace(rrig, 4)
    first, second = validated_job(rrig).job_id, second_job(rrig)
    stopping = commands(second, launchers("lingers:pass"), lost=True)     # it cannot stop its reviewer
    stopping.reviewing(ready, "lingers:pass")
    starting = commands(first, launchers("slow:1"), hold=held)
    starting.until("held")
    assert Admission(rrig.store.locks.dir).token.exists() is (held == "before-admission")
    stopping.signal(signal.SIGTERM)
    assert stopping.report()["outcome"] == UNRESOLVED and not starting.seen("report")
    assert record_of(run_dir_of(rrig, second))["state"] == "unconfirmed" and stopping.reviewers()
    assert not Admission(rrig.store.locks.dir).token.exists()
    starting.go()
    report = starting.report()
    if held == "after-admission":
        assert report["outcome"] == "reviewed" and runs_of(rrig, first) == [("ok", True)]
    else:
        assert report["outcome"] == UNRESOLVED and "while this one was being admitted" in report["reasons"][0]
        assert runs_of(rrig, first) == [("not-started", False)] and not starting.reviewers()
    assert commands(first, launchers("pass")).report()["outcome"] == ("reviewed" if held == "after-admission"
                                                                      else UNRESOLVED)


def test_the_stop_is_registered_only_when_an_admission_that_has_begun_is_over(tag, children, tmp_path):
    """Within its patience a stop waits for the start: it is recorded after that, and its first signal comes later."""
    child, seen = children(SLEEPS, tag=tag), []
    process, _polls = waiter(tag, stop=True, grace=10)
    attempt, admission = attempt_in(tmp_path, tag), process._admission()
    admission.begin()

    def other():
        wait_for((Path(attempt["run_dir"]) / RECORD).exists, 30)       # (it has seen the process; the stop comes next)
        time.sleep(0.5)
        seen.append((record_of(Path(attempt["run_dir"]))["state"], admission.commit()))
        admission.lock.release()
    thread = threading.Thread(target=other)
    thread.start()
    assert process.wait("int-1", attempt) == "cancelled"
    thread.join()
    assert seen == [("running", True)] and child.wait(timeout=10) < 0


def test_a_stop_is_not_held_up_by_a_start_that_takes_long(tag, children, tmp_path):
    """The lock is never free: the stop waits a part of its time for it. That leaves the time for a SIGTERM: a stop that
    waited longer would begin with SIGKILL."""
    child = children(SLEEPS, tag=tag)
    process, _polls = waiter(tag, stop=True, grace=6)
    attempt, begun = attempt_in(tmp_path, tag), time.monotonic()
    with process._admission().lock:
        assert process.wait("int-1", attempt) == "cancelled"
    assert time.monotonic() - begun > 1.4 and child.wait(timeout=10) == -signal.SIGTERM        # (its patience is 1.5 s)
    assert record_of(Path(attempt["run_dir"]))["state"] == "confirmed"


def test_a_stop_is_registered_as_soon_as_the_start_can_be_revoked(tag, children, tmp_path, monkeypatch):
    """Revoking comes last, when the stop can be found; until it succeeds the stop goes on, and each pass tries
    again."""
    child, tried, revoke = children(IGNORES_SIGTERM, tag=tag), [], Admission.revoke
    run_dir = Path(attempt_in(tmp_path, tag)["run_dir"])

    def failing(admission):
        tried.append(admission)
        assert record_of(run_dir)["state"] == "stopping" and not is_watched(run_dir)
        if len(tried) < 4:
            raise PermissionError("the token cannot be removed")
        revoke(admission)
    monkeypatch.setattr(Admission, "revoke", failing)
    process, _polls = waiter(tag, stop=True, grace=2)
    assert process.wait("int-1", attempt_in(tmp_path, tag)) == "cancelled"
    assert len(tried) == 4 and child.wait(timeout=10) == -signal.SIGKILL


def test_the_lock_is_free_while_a_reviewer_runs_and_while_it_is_stopped(rrig, launchers, signals):
    job_id, launcher, free = validated_job(rrig).job_id, launchers("lingers:pass"), []

    def look():
        with Admission(rrig.store.locks.dir).lock as lock:
            free.append(lock.held)
    signals.before = look

    def stop():
        asked = bool(launcher.calls) and ready("lingers:pass", Path(launcher.calls[0]["tail"][2]))
        if launcher.calls:
            look()
        return asked
    assert review(rrig, job_id, launcher, stop=stop).outcome == "reviewed"
    assert len(free) > 2 and signals.sent


def test_no_reviewer_starts_while_another_command_starts_its_own(rrig, launchers, monkeypatch):
    monkeypatch.setattr(integration_review_process, "ADMISSION_SECONDS", 0.2)
    job_id, launcher = validated_job(rrig).job_id, launchers("pass")
    with Admission(rrig.store.locks.dir).lock:
        report = review(rrig, job_id, launcher, stop=within())
    assert (report.outcome, runs_of(rrig, job_id)) == ("reviewer-unavailable", [("not-started", False)])
    assert not launcher.calls and review(rrig, job_id, launcher, stop=within()).outcome == "reviewed"


@pytest.mark.parametrize("point", ["after-request", "before-admission"])
def test_no_reviewer_starts_if_the_admission_itself_fails(rrig, launchers, point):
    """The token can be neither made nor removed: the directory of the locks became read-only."""
    job_id, launcher, locks = validated_job(rrig).job_id, launchers("pass"), rrig.store.locks.dir
    with Admission(locks).lock:                   # (the lock's file is there)
        pass
    command = reviewer(rrig, launcher, stop=within())
    command.process.fault = lambda name: locks.chmod(0o555) if name == point else None
    try:
        report = command.run(job_id, apply=True)
    finally:
        locks.chmod(0o755)
    assert (report.outcome, runs_of(rrig, job_id)) == ("reviewer-unavailable", [("not-started", False)])
    assert record_of(run_dir_of(rrig, job_id))["state"] == "ended"                 # (nothing was started)
    assert not launcher.calls and review(rrig, job_id, launcher, stop=within()).outcome == "reviewed"


def test_two_jobs_are_still_reviewed_at_the_same_time(rrig, launchers, commands):
    first, second = validated_job(rrig).job_id, second_job(rrig)
    one = commands(first, launchers("gate:pass"))
    wait_for(one.reviewers, 60)
    two = commands(second, launchers("gate:pass"))
    wait_for(lambda: two.reviewers() or two.seen("report") or two.seen("error"), 60)
    assert one.reviewers() and two.reviewers()
    for job in (first, second):
        (run_dir_of(rrig, job) / "gate").touch()
    assert [one.report()["outcome"], two.report()["outcome"]] == ["reviewed", "reviewed"]


def test_a_command_starts_safely_while_another_thread_of_the_test_process_runs(rrig, launchers, commands):
    """Issue #143: it was a fork of the test process, which may deadlock then; Python warns of that."""
    job_id, done = validated_job(rrig).job_id, threading.Event()
    thread = threading.Thread(target=done.wait, daemon=True)
    thread.start()
    try:
        with warnings.catch_warnings(record=True) as warned:      # (os.fork swallows one that is an error)
            warnings.simplefilter("always")
            command = commands(job_id, launchers("pass"))
        assert not [str(warning.message) for warning in warned if "fork" in str(warning.message)]
        assert command.report()["outcome"] == "reviewed" and command.wait() == 0 and thread.is_alive()
    finally:
        done.set()
        thread.join()
