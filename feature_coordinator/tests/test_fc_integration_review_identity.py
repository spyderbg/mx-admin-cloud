"""Issue #134, review of PR #135 (R5): a look at a process that fails says nothing about its end, and what waiting for
an attempt saw is known to the stop.

The processes are real and live all the time. Only looks fail, and only for a while or for one file: the tag scan finds
nothing (`tagged_processes`), or reading /proc/<pid>/stat or the boot ID raises an OSError (as with no free
descriptor)."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import,too-many-arguments
# pylint: disable=too-many-positional-arguments,protected-access

from __future__ import annotations

import errno
import json
import os
import signal
import time
from pathlib import Path

import pytest

from feature_coordinator import integration_review_process, review_process
from feature_coordinator.errors import CoordinatorError, SimulatedCrash
from feature_coordinator.integration_review_process import Termination
from feature_coordinator.locks import ProcessIdentity

from fc_integration_rig import github_origin, origin
from fc_integration_worker_rig import wait_for
from test_fc_integration_review import launchers, of_kind, review, rrig, validated_job, with_review
from test_fc_integration_review_process import DEADLINE_AT, IGNORES_SIGTERM, SLEEPS, Handle, alive, bounded_stop, \
    children, tag, waiter, within
from test_fc_integration_review_termination import RECORD, UNRESOLVED, attempt_in, ready, record_of, run_dir_of, \
    runs_of, signals
from test_fc_integration_validate import key, rig, seeded, tracker

BOOT_ID = "/proc/sys/kernel/random/boot_id"


class Looks:  # pylint: disable=too-few-public-methods
    """`blind`: the tag scans find nothing; `failing`: the /proc files whose reading fails, with this error."""

    def __init__(self, monkeypatch, tag):
        self.blind, self.failing, self.scans = False, {}, []
        scan, read = review_process.tagged_processes, Path.read_text

        def tagged(name, value):
            found = [] if self.blind and value == tag else scan(name, value)
            if value == tag:
                self.scans.append(found)
            return found

        def read_text(path, *args, **kwargs):
            if str(path) in self.failing:
                raise OSError(self.failing[str(path)], os.strerror(self.failing[str(path)]), str(path))
            return read(path, *args, **kwargs)
        monkeypatch.setattr(review_process, "tagged_processes", tagged)
        monkeypatch.setattr(Path, "read_text", read_text)


@pytest.fixture
def looks(monkeypatch, tag):
    made = Looks(monkeypatch, tag)
    yield made
    made.blind, made.failing = False, {}


def unconfirmed(process, attempt, child):
    """The stop must not be confirmed while *child* lives."""
    try:
        why = process.wait("int-1", attempt)
    except CoordinatorError as exc:
        assert str(child.pid) in str(exc) and alive(child)
        return
    record = Path(attempt["run_dir"]) / RECORD
    state = json.loads(record.read_text(encoding="utf-8"))["state"] if record.exists() else None
    pytest.fail(f"wait() returned {why!r} (record: {state}) while process {child.pid} is alive: {alive(child)}")


@pytest.mark.parametrize("failing", [None, "stat", "boot-id"], ids=["control", "stat-unreadable", "boot-id-unreadable"])
def test_a_known_process_whose_identity_cannot_be_read_has_not_ended(tag, children, signals, tmp_path, looks, failing):
    child = children(IGNORES_SIGTERM, tag=tag)
    signals.lost = {child.pid}

    def after_it_was_found():
        looks.blind = True
        looks.failing = {None: {}, "stat": {f"/proc/{child.pid}/stat": errno.EMFILE},
                         "boot-id": {BOOT_ID: errno.EMFILE}}[failing]
    signals.before = after_it_was_found
    process, _polls = waiter(tag, stop=True, grace=2)
    unconfirmed(process, attempt_in(tmp_path, tag), child)


@pytest.mark.parametrize("failing", ["stat", "boot-id"])
def test_a_process_whose_identity_cannot_be_read_when_it_is_found_is_not_forgotten(tag, children, tmp_path, looks,
                                                                                    failing, monkeypatch):
    """The scan finds it once, while its identity is unreadable; then that is readable and the scans are blind."""
    child = children(IGNORES_SIGTERM, tag=tag)
    looks.failing = {f"/proc/{child.pid}/stat" if failing == "stat" else BOOT_ID: errno.EMFILE}
    process, _polls = waiter(tag, stop=True, grace=2)
    real = integration_review_process.time.sleep

    def later(seconds):                           # the first pause of the stop: one pass is over
        looks.blind, looks.failing = True, {}
        real(seconds)
    monkeypatch.setattr(integration_review_process.time, "sleep", later)
    unconfirmed(process, attempt_in(tmp_path, tag), child)


@pytest.mark.parametrize("blind", [False, True], ids=["control", "one-scan-misses-it"])
def test_a_recovered_attempt_whose_process_was_seen_goes_on_when_a_scan_misses_it(tag, children, tmp_path, looks,
                                                                                   blind):
    """No handle, nobody asked it to stop, the deadline is far: the attempt lasts as long as its process."""
    child = children(SLEEPS, tag=tag)
    process, polls = waiter(tag)
    fault, enough = process.fault, 6

    def poll(name):
        fault(name)
        looks.blind = blind and len(polls) == 1   # the second look only
        if len(polls) == enough:
            raise SimulatedCrash("waited long enough")
    process.fault = poll
    try:
        why = process.wait("int-1", attempt_in(tmp_path, tag))
    except SimulatedCrash:
        return
    pytest.fail(f"wait() returned {why!r} after {len(polls)} poll(s) while process {child.pid} is alive: "
                f"{alive(child)}")


@pytest.mark.parametrize("kind", ["recovered", "descendant-of-ours"])
@pytest.mark.parametrize("blind", [False, True], ids=["control", "the-stop-finds-nothing"])
def test_what_wait_saw_is_known_to_the_stop(tag, children, signals, tmp_path, looks, kind, blind):
    """wait() finds the process; from the moment the stop begins no scan does. Its identity can be read all the time."""
    child = children(IGNORES_SIGTERM, tag=tag)
    signals.lost = {child.pid}
    process, polls = waiter(tag, Handle(None, None, 0) if kind != "recovered" else None, grace=2)

    def stop():
        looks.blind = blind and bool(polls)
        return bool(polls)
    process.stop = stop
    attempt = attempt_in(tmp_path, tag)
    unconfirmed(process, attempt, child)
    assert looks.scans[0] == [child.pid]
    assert child.pid in [entry["pid"] for entry in record_of(Path(attempt["run_dir"]))["processes"]]


@pytest.mark.parametrize("failing", [False, True], ids=["control", "one-listing-fails"])
def test_a_stop_goes_on_when_the_processes_cannot_be_listed_once(tag, children, tmp_path, monkeypatch, failing):
    child, real, listed = children(SLEEPS, tag=tag), os.listdir, []

    def listdir(path="."):
        if str(path) == "/proc":
            listed.append(path)
            if failing and len(listed) == 2:      # wait's own look, then the first one of the stop
                raise OSError(errno.EMFILE, os.strerror(errno.EMFILE), path)
        return real(path)
    monkeypatch.setattr(os, "listdir", listdir)
    process, _polls = waiter(tag, stop=True, grace=10)
    try:
        assert process.wait("int-1", attempt_in(tmp_path, tag)) == "cancelled"
    except OSError as exc:
        pytest.fail(f"the stop was abandoned ({exc}) while process {child.pid} is alive: {alive(child)}")
    assert child.wait(timeout=10) < 0


@pytest.mark.parametrize("failing", [False, True], ids=["control", "stat-unreadable"])
def test_no_reviewer_starts_while_the_identity_of_a_recorded_process_cannot_be_read(rrig, launchers, tag, children,
                                                                                     looks, failing):
    child = children(SLEEPS)                      # its tag cannot be read any more: only the record knows it
    run_dir = rrig.state / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
    run_dir.mkdir(parents=True)
    known = ProcessIdentity.of_pid(child.pid)
    assert Termination(run_dir, "rva-0001", tag, "cancelled", "unconfirmed", [known]).save("unconfirmed") == ""
    job_id, launcher = validated_job(rrig).job_id, launchers("pass")
    looks.failing = {f"/proc/{child.pid}/stat": errno.EMFILE} if failing else {}
    report = review(rrig, job_id, launcher, stop=within())
    assert (report.outcome, len(launcher.calls)) == (UNRESOLVED, 0), f"{report.outcome}, alive: {alive(child)}"


@pytest.mark.parametrize("blind", [False, True], ids=["control", "a-later-scan-misses-it"])
def test_a_recovered_attempt_is_not_closed_and_no_second_reviewer_starts_while_the_first_one_lives(
        rrig, launchers, monkeypatch, blind):
    """The whole review: the first command crashes while its reviewer works; the next one sees that reviewer, then one
    scan misses it."""
    with_review(rrig, max_attempts=2)
    job_id, launcher = validated_job(rrig).job_id, launchers("deaf", "pass")
    with pytest.raises(SimulatedCrash):
        review(rrig, job_id, launcher, faults=("while-waiting",))
    wait_for(lambda: ready("deaf", run_dir_of(rrig, job_id)))
    real, looks, first = review_process.tagged_processes, [], of_kind(rrig, job_id, "review-attempt")[0]["tag"]

    def scan(name, value):
        looks.extend([value] if value == first else [])
        return [] if blind and value == first and len(looks) == 3 else real(name, value)
    monkeypatch.setattr(review_process, "tagged_processes", scan)       # (look 1: the message; 2: wait; 3: wait again)
    seen = []
    launcher.before = lambda _run_dir: seen.append((alive(launcher.handles[0]), runs_of(rrig, job_id)))
    review(rrig, job_id, launcher, stop=within(4))
    assert [lives for lives, _runs in seen] in ([], [False]), \
        f"a second reviewer was started while the first one was alive; its attempt was recorded as {seen[0][1]}"


# -- UNKNOWN blocks, and is no authority for a signal ----------------------------------------------------------------

def test_a_process_that_cannot_be_identified_is_not_signalled_until_it_can(tag, children, signals, tmp_path, looks):
    child, sent = children(SLEEPS, tag=tag), []
    looks.failing = {f"/proc/{child.pid}/stat": errno.EMFILE}
    process, _polls = waiter(tag, stop=True, grace=10)
    begin = time.monotonic()
    living = integration_review_process.Termination.living

    def later(record):
        if looks.failing and time.monotonic() - begin > 0.5:
            sent.extend(signals.sent)
            looks.failing = {}
        return living(record)
    integration_review_process.Termination.living = later
    try:
        assert process.wait("int-1", attempt_in(tmp_path, tag)) == "cancelled"
    finally:
        integration_review_process.Termination.living = living
    assert not sent and [pid for pid, _number, _at in signals.sent] == [child.pid]
    assert child.wait(timeout=10) == -signal.SIGTERM


def test_our_own_process_is_stopped_through_its_handle_when_it_cannot_be_identified(tag, children, tmp_path, looks):
    """The handle says that it lives: a child that was not reaped keeps its PID. That it has ended is confirmed only by
    a look that succeeds."""
    child, attempt = children(SLEEPS), attempt_in(tmp_path, tag)                   # (no scan finds it either)
    looks.failing = {f"/proc/{child.pid}/stat": errno.EMFILE}
    process, _polls = waiter(tag, child, stop=True, grace=2)
    with pytest.raises(integration_review_process.UnconfirmedTermination, match=str(child.pid)):
        process.wait("int-1", attempt)
    assert child.returncode == -signal.SIGTERM
    looks.failing = {}
    assert process.wait("int-1", attempt) == "cancelled" and not process.handles


def test_a_stop_is_given_up_in_time_while_the_processes_cannot_be_listed(tag, tmp_path, monkeypatch):
    begun = time.monotonic()
    process, _polls = waiter(tag, stop=True, grace=2)
    with monkeypatch.context() as patch, pytest.raises(integration_review_process.UnconfirmedTermination):
        patch.setattr(os, "listdir", unlisted(os.listdir))
        process.wait("int-1", attempt_in(tmp_path, tag))
    assert time.monotonic() - begun < 20


@pytest.mark.parametrize("state", ["stopping", "running"])
def test_no_reviewer_starts_while_the_processes_cannot_be_listed(rrig, tag, monkeypatch, state):
    run_dir = rrig.state / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
    run_dir.mkdir(parents=True)
    assert Termination(run_dir, "rva-0001", tag, "cancelled" if state == "stopping" else "").save(state) == ""
    assert integration_review_process.unresolved_stop(rrig.jobs) == ""
    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", unlisted(os.listdir))
        assert "cannot be listed" in integration_review_process.unresolved_stop(rrig.jobs)


def unlisted(real):
    def listdir(path="."):
        if str(path) == "/proc":
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE), path)
        return real(path)
    return listdir
