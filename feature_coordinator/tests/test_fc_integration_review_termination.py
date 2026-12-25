"""Issue #134, review of PR #135 (R1-R3): stopping the processes of an integration review attempt when their end cannot
be confirmed, or not in time.

R1  while the end of a stopped reviewer is not confirmed nothing of the attempt is collected or decided and no reviewer
    starts — in the command that stopped it, in every later one, after an operator's abort and for every other job.
R2  a stop has ONE budget, shorter than the grace after which the Worker kills the command; a command that is killed
    all the same leaves a record of the stop, and the next one finishes it.
R3  a process once seen as the attempt's counts until it has ended, whatever a later scan finds; one empty scan
    confirms nothing; and no PID is signalled that was not verified.

A process "that cannot be stopped" is a real process whose signals are lost (`signals`). The Worker's part runs with a
real stage process that gets the Worker's own SIGTERM and SIGKILL (SignalledStages). Every wait is bounded; no model, no
network, no production Worker."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import,too-many-arguments
# pylint: disable=too-many-positional-arguments,protected-access

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest

from feature_coordinator import integration_review_process, review_process
from feature_coordinator.errors import CoordinatorError, SimulatedCrash
from feature_coordinator.integration import JobState, abort_job
from feature_coordinator.integration_config import DEFAULT_STAGE_TIMEOUTS
from feature_coordinator.integration_schema import evidence_digest
from feature_coordinator.integration_slot import execution_owner
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.review_process import REVIEW_TAG_ENV, result_path
from feature_coordinator.supervisor import install_termination_handlers, stop_requested, tagged_processes

from fc_integration_rig import OPERATOR, Rig, github_origin, origin
from fc_integration_worker_rig import Clock, ForkedStages, events_of, poll, schedule, scheduling, settle, wait_for
from test_fc_integration_review import FakeGates, X_PY, inspected_on, launchers, of_kind, review, reviewer, rrig, \
    validated_job
from test_fc_integration_review_process import DEADLINE_AT, IGNORES_SIGTERM, NOBODY, SLEEPS, Handle, alive, \
    attempt_of, bounded_stop, children, tag, waiter, within
from test_fc_integration_validate import key, rig, seeded, tracker

UNRESOLVED = "termination-unresolved"
RECORD = "termination.json"
# Told to end (SIGTERM), it does so once the file argv[1] exists.
ENDS_WHEN_RELEASED = f"""import os, signal, sys, time
def stopped(*_args):
    while not os.path.exists(sys.argv[1]):
        time.sleep(0.01)
    sys.exit(7)
signal.signal(signal.SIGTERM, stopped)
{SLEEPS}"""


class Signals:  # pylint: disable=too-few-public-methods
    """What this test process sends. `lost`: the PIDs whose signals never arrive (None: everybody's); *before*: called
    before each signal is sent."""

    def __init__(self) -> None:
        self.lost: set[int] | None = set()
        self.sent: list[tuple[int, int, float]] = []
        self.before: Callable[[], None] = lambda: None

    def arrives(self, pid: int, number: int) -> bool:
        if number == 0:
            return True
        self.before()
        self.sent.append((pid, number, time.monotonic()))
        return self.lost is not None and pid not in self.lost


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch, launchers: Any, children: Any) -> Iterator[Signals]:
    made, kill, send = Signals(), os.kill, signal.pidfd_send_signal

    def killed(pid: int, number: int) -> None:
        if made.arrives(pid, number):
            kill(pid, number)

    def sent(descriptor: int, number: int, *rest: Any) -> None:
        info = Path(f"/proc/self/fdinfo/{descriptor}").read_text(encoding="ascii")
        if made.arrives(int(re.findall(r"^Pid:\s*(-?\d+)$", info, re.M)[0]), number):
            send(descriptor, number, *rest)
    monkeypatch.setattr(os, "kill", killed)
    monkeypatch.setattr(signal, "pidfd_send_signal", sent)
    yield made
    made.lost, made.before = set(), lambda: None        # (the clean-up of the other fixtures must arrive)


def with_grace(rig: Rig, seconds: int) -> None:
    """The termination grace: short where a stop is to fail, longer where it is to succeed on a busy machine too."""
    rig.config = dataclasses.replace(rig.config, runtime=dataclasses.replace(rig.config.runtime,
                                                                             terminate_grace_seconds=seconds))


def run_dir_of(rig: Rig, job_id: str) -> Path:
    return Path(of_kind(rig, job_id, "review-attempt")[-1]["run_dir"])


def record_of(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / RECORD).read_text(encoding="utf-8"))


def runs_of(rig: Rig, job_id: str) -> list[tuple[str, bool]]:
    return [(run["status"], run["counted"]) for run in of_kind(rig, job_id, "review-run")]


def ready(mode: str, run_dir: Path) -> bool:
    """The reviewer of *mode* is where the test needs it: it has answered, or its CLI runs."""
    if mode.startswith("lingers:"):
        return result_path(run_dir).exists()
    started = run_dir / "stdout.jsonl"
    return started.exists() and (mode != "stubborn" or "ready" in started.read_text(encoding="utf-8"))


def stopped_once_ready(rig: Rig, launcher: Any, act: Callable[[], bool]) -> Callable[[], bool]:
    """A command's stop signal: *act* is called once, when its reviewer is `ready`; its answer is the signal."""
    limit, state = within(), {"done": False, "stop": False}

    def stop() -> bool:
        last = launcher.calls[-1] if launcher.calls and not state["done"] else None
        if last is not None and ready(last["mode"], Path(last["tail"][2])):
            state["done"] = True
            state["stop"] = act()
        return state["stop"] or limit()
    return stop


@pytest.fixture
def stuck(rrig: Rig, launchers: Any, signals: Signals) -> Callable[..., tuple[str, Any, Any]]:
    """(job, launcher, report) of a review that was to stop its reviewer — cancelled, or the job *abort*ed — and could
    not: the signals to it are lost."""
    def make(mode: str, *, abort: bool = False) -> tuple[str, Any, Any]:
        job_id, launcher = validated_job(rrig).job_id, launchers(mode, "pass")

        def act() -> bool:
            signals.lost = {launcher.handles[0].pid}
            if abort:
                abort_job(rrig.jobs, job_id, "operator stops the review", actor=OPERATOR, apply=True)
            return not abort
        report = review(rrig, job_id, launcher, stop=stopped_once_ready(rrig, launcher, act))
        assert alive(launcher.handles[0]) and ready(mode, Path(launcher.calls[0]["tail"][2]))
        return job_id, launcher, report
    return make


# -- R1: fail closed ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["lingers:pass", "deaf"], ids=["valid-result", "no-result"])
def test_nothing_is_collected_and_no_reviewer_starts_until_the_end_is_confirmed(rrig: Rig, stuck: Any,
                                                                                signals: Signals, mode: str):
    job_id, launcher, report = stuck(mode)
    process, run_dir, answered = launcher.handles[0], run_dir_of(rrig, job_id), mode != "deaf"
    assert result_path(run_dir).exists() is answered
    for _command in range(3):                     # the one that was to stop it, and two later ones
        assert report.outcome == UNRESOLVED and not report.ok, (report.outcome, report.reasons)
        assert str(process.pid) in report.reasons[0] and alive(process)
        assert runs_of(rrig, job_id) == [] and of_kind(rrig, job_id, "review") == []
        assert rrig.state_of(job_id) is JobState.IN_REVIEW and len(launcher.calls) == 1
        record = record_of(run_dir)
        assert (record["cause"], record["state"]) == ("cancelled", "unconfirmed")
        assert ProcessIdentity.of_pid(process.pid).to_dict() in record["processes"]
        report = review(rrig, job_id, launcher, stop=within())
    signals.lost = set()
    with_grace(rrig, 6)
    if not answered:
        process.kill()                            # it ends without a result
    report = review(rrig, job_id, launcher, stop=within())
    assert report.outcome == "reviewed" and record_of(run_dir)["state"] == "confirmed", report.reasons
    assert process.wait(timeout=10) == -signal.SIGKILL
    # its answer counts now; without one the attempt was cancelled, not interrupted: given back, and a new one ran
    assert runs_of(rrig, job_id) == ([("ok", True)] if answered else [("cancelled", False), ("ok", True)])
    assert len(launcher.calls) == (1 if answered else 2)


def test_a_later_command_counts_the_recorded_process_also_when_no_scan_finds_it(rrig: Rig, stuck: Any, signals: Signals,
                                                                                monkeypatch: pytest.MonkeyPatch):
    """Its valid result lies there, the handle is gone with the first command, and its tag cannot be read."""
    job_id, launcher, _report = stuck("lingers:pass")
    monkeypatch.setattr(review_process, "tagged_processes", lambda _name, _value: [])
    signals.lost, signals.sent = set(), []        # a signal would arrive now, but a process not verified gets none
    report = review(rrig, job_id, launcher, stop=within())
    assert report.outcome == UNRESOLVED and alive(launcher.handles[0]), (report.outcome, report.reasons)
    assert runs_of(rrig, job_id) == [] and len(launcher.calls) == 1 and not signals.sent
    launcher.handles[0].kill()
    launcher.handles[0].wait(timeout=10)
    assert review(rrig, job_id, launcher, stop=within()).outcome == "reviewed"       # it has ended: its answer counts


@pytest.mark.parametrize("mode", ["lingers:pass", "deaf"], ids=["valid-result", "no-result"])
def test_a_stop_whose_command_died_is_finished_by_the_next_command(rrig: Rig, launchers: Any, signals: Signals,
                                                                   mode: str):
    """The command dies at its first signal: nothing was stopped yet, but the stop is on record, with its cause."""
    job_id, launcher = validated_job(rrig).job_id, launchers(mode, "pass")

    def dies() -> None:
        signals.before = lambda: None
        raise SimulatedCrash("at the first signal")

    def act() -> bool:
        signals.before = dies
        return True
    with pytest.raises(SimulatedCrash):
        review(rrig, job_id, launcher, stop=stopped_once_ready(rrig, launcher, act))
    process, run_dir = launcher.handles[0], run_dir_of(rrig, job_id)
    assert alive(process) and runs_of(rrig, job_id) == []
    record = record_of(run_dir)
    assert (record["cause"], record["state"]) == ("cancelled", "stopping")
    assert [entry["pid"] for entry in record["processes"]] == [process.pid]
    with_grace(rrig, 6)
    report = review(rrig, job_id, launcher, stop=within())      # nobody asked THIS command to stop
    assert report.outcome == "reviewed", (report.outcome, report.reasons)
    assert not alive(process) and record_of(run_dir)["state"] == "confirmed"
    assert runs_of(rrig, job_id) == ([("ok", True)] if mode != "deaf" else [("cancelled", False), ("ok", True)])


@pytest.mark.parametrize("mode", ["stubborn", "hang"], ids=["no-result", "result-cancelled"])
def test_a_cancelled_attempt_stays_cancelled_when_a_later_command_records_it_after_the_deadline(
        rrig: Rig, launchers: Any, mode: str):
    job_id, launcher = validated_job(rrig).job_id, launchers(mode, "pass")
    with_grace(rrig, 6)
    with pytest.raises(SimulatedCrash):           # stopped and confirmed; the command dies before it records the run
        review(rrig, job_id, launcher, faults=("before-collect",),
               stop=stopped_once_ready(rrig, launcher, lambda: True))
    assert (record_of(run_dir_of(rrig, job_id))["state"], runs_of(rrig, job_id)) == ("confirmed", [])
    limit = within()
    review(rrig, job_id, launcher, wall=lambda: time.time() + 100_000.0, stop=limit)
    assert runs_of(rrig, job_id)[0] == ("cancelled", False)


@pytest.mark.parametrize("why, late, status", [
    ("cancelled", 0, "cancelled"), ("cancelled", -1, "cancelled"), ("deadline", -1, "timeout"), (None, 0, "timeout"),
    (None, -1, "interrupted")])
def test_an_attempt_without_an_answer_is_recorded_by_why_it_ended(tag: str, tmp_path: Path, why: str | None, late: int,
                                                                  status: str):
    """Cancelled, stopped at the deadline (also just past it) and ended by itself are three different things."""
    attempt = {**attempt_in(tmp_path, tag), "at": "2029-12-31T00:00:00Z", "head_sha": "a", "tree_sha": "b"}
    (Path(attempt["run_dir"]) / "stdout.jsonl").touch()                 # the CLI was started
    process, _polls = waiter(tag, wall=DEADLINE_AT + late)
    run = process.collect("int-1", attempt, why)
    assert (run["status"], run["counted"]) == (status, status != "cancelled")


def test_a_valid_answer_is_decided_also_when_the_command_was_asked_to_stop(rrig: Rig, launchers: Any):
    job_id, launcher = validated_job(rrig).job_id, launchers("lingers:pass")
    with_grace(rrig, 6)
    report = review(rrig, job_id, launcher, stop=stopped_once_ready(rrig, launcher, lambda: True))
    assert report.outcome == "reviewed" and runs_of(rrig, job_id) == [("ok", True)], report.reasons
    assert record_of(run_dir_of(rrig, job_id))["state"] == "confirmed" and launcher.handles[0].returncode is not None


def test_a_stop_that_finds_nothing_left_is_on_record_too(tag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The reviewer ended between the look and the stop, and the command dies: its cause must not be lost."""
    process, _polls = waiter(tag, Handle(None, 0), stop=True)

    def dies(_seconds: float) -> None:
        raise SimulatedCrash("while the end is confirmed")
    monkeypatch.setattr(time, "sleep", dies)
    with pytest.raises(SimulatedCrash):
        process.wait("int-1", attempt_in(tmp_path, tag))
    record = record_of(tmp_path / tag.replace("review-", "attempt-"))
    assert (record["cause"], record["state"], record["processes"]) == ("cancelled", "stopping", [])


def second_job(rig: Rig) -> str:
    job_id = inspected_on(rig, "integration/other", {"cli/src/kiddo_cli/y.py": X_PY}).job_id
    assert rig.validate(job_id, gates=FakeGates()).outcome == "validated"
    return job_id


def test_after_an_abort_nothing_is_recorded_and_no_job_starts_a_reviewer_until_it_has_ended(rrig: Rig, stuck: Any,
                                                                                            signals: Signals):
    job_id, launcher, report = stuck("deaf", abort=True)
    assert report.outcome == UNRESOLVED and "ABORTED" in " ".join(report.messages), (report.outcome, report.reasons)
    assert rrig.state_of(job_id) is JobState.ABORTED and runs_of(rrig, job_id) == []
    record = record_of(run_dir_of(rrig, job_id))
    assert (record["cause"], record["state"]) == ("meanwhile", "unconfirmed")
    other = second_job(rrig)
    for apply in (False, True):
        report = review(rrig, other, launcher, apply=apply, stop=within())
        assert report.outcome == UNRESOLVED and job_id in report.reasons[0], (report.outcome, report.reasons)
    assert of_kind(rrig, other, "review-attempt") == [] and rrig.state_of(other) is JobState.VALIDATING
    assert len(launcher.calls) == 1 and alive(launcher.handles[0])
    signals.lost = set()
    launcher.handles[0].kill()
    launcher.handles[0].wait(timeout=10)
    assert review(rrig, other, launcher, stop=within()).outcome == "reviewed"       # nothing has to be cleared by hand


def test_an_abort_whose_reviewer_was_stopped_leaves_a_confirmed_record(rrig: Rig, launchers: Any):
    job_id, launcher = validated_job(rrig).job_id, launchers("deaf")

    def act() -> bool:
        abort_job(rrig.jobs, job_id, "operator stops the review", actor=OPERATOR, apply=True)
        return False
    report = review(rrig, job_id, launcher, stop=stopped_once_ready(rrig, launcher, act))
    record = record_of(run_dir_of(rrig, job_id))
    assert report.outcome == "changed-meanwhile" and (record["cause"], record["state"]) == ("meanwhile", "confirmed")
    assert runs_of(rrig, job_id) == [] and launcher.handles[0].returncode is not None


def test_a_reviewer_that_ends_by_itself_leaves_no_record_of_a_stop(rrig: Rig, launchers: Any):
    job_id = validated_job(rrig).job_id
    assert review(rrig, job_id, launchers("pass"), stop=within()).outcome == "reviewed"
    record = record_of(run_dir_of(rrig, job_id))
    assert runs_of(rrig, job_id) == [("ok", True)] and (record["state"], record["cause"]) == ("ended", "")


GOOD = {"schema": 1, "attempt": "rva-0001", "cause": "cancelled", "state": "unconfirmed", "processes": [],
        "requested_at": "2030-01-01T00:00:00Z", "updated_at": "2030-01-01T00:00:00Z"}


def sealed(**change: Any) -> str:
    """The record GOOD with *change*, complete: with its digest."""
    data = {**GOOD, **change}
    return json.dumps({"sha256": evidence_digest(data), **data})


@pytest.mark.parametrize("change", [None, {"tag": "review-0123456789abcdef"}, {"state": "ended"}, {"cause": "bored"},
                                    {"schema": 2}, {"processes": [{"pid": 1}]}, {"more": 1}, {"cause": "unknown"},
                                    {"state": "running"}, {"sha256": "0" * 64}],
                         ids=["not-json", "another-tag", "state", "cause", "schema", "processes", "keys", "lost-cause",
                              "no-stop", "digest"])
def test_a_record_that_cannot_be_read_counts_as_unconfirmed(rrig: Rig, launchers: Any, tag: str, tmp_path: Path,
                                                            change: dict[str, Any] | None):
    run_dir = rrig.state / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
    run_dir.mkdir(parents=True)
    text = "{ not json" if change is None else sealed(**{"tag": tag, **change})
    (run_dir / RECORD).write_text(text, encoding="utf-8")
    process, _polls = waiter(tag)
    with pytest.raises(CoordinatorError, match="cannot be read"):                    # its own attempt is not collected
        process.wait("int-1", {**attempt_of(tag), "run_dir": str(run_dir)})
    job_id, launcher = validated_job(rrig).job_id, launchers("pass")
    report = review(rrig, job_id, launcher, stop=within())                           # and nobody's reviewer starts
    assert report.outcome == UNRESOLVED and str(run_dir) in report.reasons[0] and not launcher.calls
    (run_dir / RECORD).write_text(sealed(tag=tag), encoding="utf-8")
    assert review(rrig, job_id, launcher, stop=within()).outcome == "reviewed"       # readable, and nothing of it lives


@pytest.mark.parametrize("cause, told", [("deadline", "deadline"), ("cancelled", "cancelled"),
                                         ("meanwhile", "meanwhile"), ("orphaned", None)])
def test_a_stop_on_record_is_finished_with_its_own_cause(tag: str, children: Any, tmp_path: Path, cause: str,
                                                         told: str | None):
    ours, attempt = children(SLEEPS, tag=tag), attempt_in(tmp_path, tag)
    (Path(attempt["run_dir"]) / RECORD).write_text(sealed(tag=tag, cause=cause), encoding="utf-8")
    process, _polls = waiter(tag)                  # not past the deadline, not asked to stop, the job still IN_REVIEW
    assert process.wait("int-1", attempt) == told
    assert ours.wait(timeout=10) == -signal.SIGTERM
    record = record_of(Path(attempt["run_dir"]))
    assert (record["cause"], record["state"], record["requested_at"]) == (cause, "confirmed", GOOD["requested_at"])
    assert [entry["pid"] for entry in record["processes"]] == [ours.pid]


@pytest.mark.parametrize("state, blind, recorded, outcome", [
    ("confirmed", 0, True, "reviewed"), ("stopping", 0, False, UNRESOLVED), ("unconfirmed", 2, False, UNRESOLVED),
    ("unconfirmed", 5, False, UNRESOLVED), ("unconfirmed", 6, False, "reviewed"),
    ("unconfirmed", 99, True, UNRESOLVED)])
def test_a_reviewer_starts_only_if_no_process_of_an_unconfirmed_stop_is_found(  # pylint: disable=too-many-locals
        rrig: Rig, launchers: Any, tag: str, children: Any, monkeypatch: pytest.MonkeyPatch, state: str, blind: int,
        recorded: bool, outcome: str):
    """Found by its tag, which the first *blind* scans miss (three are made before the attempt is recorded and three
    before its reviewer starts: the residual limit), or, if it was *recorded*, by its identity, whatever the scans
    find."""
    run_dir = rrig.state / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
    run_dir.mkdir(parents=True)
    left = ProcessIdentity.of_pid(children(SLEEPS, tag=tag).pid)
    assert left is not None
    (run_dir / RECORD).write_text(sealed(tag=tag, state=state, processes=[left.to_dict()] if recorded else []),
                                  encoding="utf-8")
    real, looks = review_process.tagged_processes, []

    def scan(name: str, value: str) -> list[int]:
        looks.extend([value] if value == tag else [])
        return [] if value == tag and len(looks) <= blind else real(name, value)
    job_id = validated_job(rrig).job_id
    monkeypatch.setattr(review_process, "tagged_processes", scan)
    assert review(rrig, job_id, launchers("pass"), stop=within()).outcome == outcome


# -- R2: one budget, and the hand-over to recovery ------------------------------------------------------------------

class FakeTime:  # pylint: disable=too-few-public-methods
    """time.monotonic and time.sleep, also as subprocess uses them: nothing takes time but sleeping."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.start = self.now = 1000.0
        patch.setattr(time, "monotonic", lambda: self.now)
        patch.setattr(time, "sleep", self.sleep)
        patch.setattr(subprocess, "_time", lambda: self.now)

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        assert self.now - self.start < 1000, "the stop does not end"


@pytest.mark.parametrize("grace", [1, 2, 10, 60])
@pytest.mark.parametrize("descendants", [0, 2])
def test_a_stop_that_does_not_succeed_ends_before_the_worker_would_kill_the_command(
        tag: str, children: Any, signals: Signals, monkeypatch: pytest.MonkeyPatch, grace: int, descendants: int):
    own = children(SLEEPS, tag=tag)
    late = [children(SLEEPS, tag=tag) for _ in range(descendants)]
    signals.lost = None
    process, _polls = waiter(tag, own, stop=True, grace=grace)
    clock = FakeTime(monkeypatch)
    with contextlib.suppress(CoordinatorError):
        process.wait("int-1", attempt_of(tag))
    spent, limit = clock.now - clock.start, min(grace, 10)
    assert spent < limit, f"the stop took {spent:.1f} s; the Worker kills the command after {grace} s"
    for child in (own, *late):
        kills = [at - clock.start for pid, number, at in signals.sent if pid == child.pid and number == signal.SIGKILL]
        assert kills and min(kills) <= limit / 2 + 0.2           # one time for all of them, not one after another


def test_a_stop_that_was_held_up_still_kills_and_confirms(tag: str, children: Any, monkeypatch: pytest.MonkeyPatch):
    """One look at /proc (or one write) takes longer than the whole budget: the stop does not give up without having
    tried."""
    own = children(IGNORES_SIGTERM, tag=tag)
    clock, real, looks = FakeTime(monkeypatch), review_process.tagged_processes, []

    def scan(name: str, value: str) -> list[int]:
        looks.append(1)
        clock.now += 20 if len(looks) == 2 else 0             # the first look of the stop itself
        return real(name, value)
    monkeypatch.setattr(review_process, "tagged_processes", scan)
    process, _polls = waiter(tag, own, stop=True, grace=10)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert own.returncode == -signal.SIGKILL and not process.handles


def test_a_stop_whose_last_process_ends_at_the_last_moment_is_confirmed(tag: str, monkeypatch: pytest.MonkeyPatch):
    clock = FakeTime(monkeypatch)
    monkeypatch.setattr(integration_review_process, "attempt_processes", lambda _running:
                        ("running", [NOBODY]) if clock.now < clock.start + 7.99 else ("gone", []))
    process, _polls = waiter(tag, stop=True, grace=10)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert 8 <= clock.now - clock.start < 8.3


def test_the_first_signal_does_not_wait_for_the_disk_and_the_end_is_durable(
        tag: str, children: Any, signals: Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    own, attempt, synced, before = children(SLEEPS, tag=tag), attempt_in(tmp_path, tag), [], []
    fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda descriptor: (synced.append(1), fsync(descriptor))[1])
    signals.before = lambda: before.append((len(synced), record_of(Path(attempt["run_dir"]))["state"]))
    process, _polls = waiter(tag, own, stop=True, grace=10)
    assert process.wait("int-1", attempt) == "cancelled"
    assert before == [(0, "stopping")] and synced
    assert [path.name for path in Path(attempt["run_dir"]).iterdir()] == [RECORD]


def test_a_stop_that_cannot_be_confirmed_raises_and_keeps_the_handle(tag: str, children: Any, signals: Signals,
                                                                     monkeypatch: pytest.MonkeyPatch):
    own = children(SLEEPS)                        # no scan ever finds it: only the handle knows
    signals.lost = {own.pid}
    process, _polls = waiter(tag, own, stop=True, grace=10)
    FakeTime(monkeypatch)
    with pytest.raises(CoordinatorError, match=rf"cancelled.*\[{own.pid}\].*not confirmed; .*could not be recorded"):
        process.wait("int-1", attempt_of(tag))
    assert process.handles == {tag: own} and alive(own)


def test_no_new_attempt_starts_once_the_command_was_asked_to_stop(rrig: Rig, launchers: Any):
    """A recovered attempt is stopped and recorded; a new reviewer would only be started to be stopped again."""
    job_id, launcher = validated_job(rrig).job_id, launchers("deaf")
    with pytest.raises(SimulatedCrash):
        review(rrig, job_id, launcher, faults=("while-waiting",))
    wait_for(lambda: ready("deaf", run_dir_of(rrig, job_id)))
    report = review(rrig, job_id, launcher, stop=lambda: True)
    assert report.outcome == "cancelled" and runs_of(rrig, job_id) == [("cancelled", False)], report.reasons
    assert len(launcher.calls) == 1 and len(of_kind(rrig, job_id, "review-attempt")) == 1


class SignalledStages(ForkedStages):
    """ForkedStages whose stage process gets the Worker's signals, as a real stage command does: its tagged stand-in
    passes SIGTERM on, and when the stand-in is killed with SIGKILL the stage process is killed at once too. A review
    stops on SIGTERM (integration_commands._stop_on_signals)."""

    STAND_IN = ("import os, signal, sys\n"
                "signal.signal(signal.SIGTERM, lambda *_: os.kill(int(sys.argv[2]), signal.SIGTERM))\n"
                "print('ready', flush=True)\n"
                "os.read(int(sys.argv[1]), 1)")

    def __call__(self, tail: list[str], log_name: str, env: dict[str, str]) -> subprocess.Popen:
        stage, job, stage_tag = tail[1], tail[3], next(v for v in env.values() if str(v).startswith("istage-"))
        self.calls.append({"stage": stage, "job": job, "tail": list(tail), "log": log_name, "env": dict(env),
                           "tag": stage_tag})
        self.tags[job] = stage_tag
        ended, stage_ends = os.pipe()             # closed when the stage process has ended
        killed, stand_in_lives = os.pipe()        # closed when the stand-in has ended

        def ends_with_the_stand_in() -> None:
            os.read(killed, 1)
            os._exit(137)
        pid = os.fork()
        if pid == 0:   # the stage process
            code = 70
            try:
                os.close(ended)
                os.close(stand_in_lives)
                install_termination_handlers()
                threading.Thread(target=ends_with_the_stand_in, daemon=True).start()
                self._arm(stage, job)
                code = self.work(stage, job, log_name)
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                (self.marks / f"error-{job}-{os.getpid()}").write_text(repr(exc), encoding="utf-8")
            finally:
                os._exit(code)
        os.close(stage_ends)
        os.close(killed)
        proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", self.STAND_IN, str(ended), str(pid)], env=dict(env),  # pylint: disable=consider-using-with
                                pass_fds=[ended, stand_in_lives], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        assert proc.stdout is not None and proc.stdout.readline() == b"ready\n"
        proc.stdout.close()
        os.close(ended)
        os.close(stand_in_lives)
        self.handles.append(proc)
        self.reap()
        self.children[job] = pid
        self.forked.append(pid)
        self.ever.append(pid)
        return proc

    def _run(self, stage: str, job: str, faults: tuple[str, ...]) -> Any:
        if stage != "review":
            return super()._run(stage, job, faults)
        return reviewer(self.rig, self.launcher, stop=stop_requested).run(job, apply=True, actor="worker-service")


@pytest.fixture
def staged(rrig: Rig, launchers: Any) -> Iterator[Callable[..., tuple[str, SignalledStages, Clock]]]:
    """The Worker has started the `review` stage of a job, whose reviewer of *mode* is `ready`."""
    made: list[SignalledStages] = []

    def make(mode: str, grace: int) -> tuple[str, SignalledStages, Clock]:
        with_grace(rrig, grace)
        # the stage's deadline comes before its attempt's, so the Worker stops the command and not the reviewer
        scheduling(rrig, stages=("review",), stage_timeouts={**DEFAULT_STAGE_TIMEOUTS, "review": 60})
        job_id, runner, clock = validated_job(rrig).job_id, None, Clock(time.time())
        runner = SignalledStages(rrig, gates=FakeGates(inspect_git=False), launcher=launchers(mode))
        made.append(runner)
        assert poll(rrig, runner, clock).started == [job_id]
        wait_for(lambda: of_kind(rrig, job_id, "review-attempt") and ready(mode, run_dir_of(rrig, job_id)), 60)
        return job_id, runner, clock
    yield make
    for runner in made:
        for attempt in [a for j in rrig.jobs.list() for a in j.evidence if a["kind"] == "review-attempt"]:
            for pid in tagged_processes(REVIEW_TAG_ENV, attempt["tag"]):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        runner.cleanup()
        for pid in runner.ever:
            with contextlib.suppress(OSError):
                os.waitpid(pid, 0)


def attempt_tag(rig: Rig, job_id: str) -> str:
    return of_kind(rig, job_id, "review-attempt")[0]["tag"]


def until_reviewed(rig: Rig, runner: SignalledStages, clock: Clock, job_id: str) -> None:
    """The Worker goes on by itself until the job is reviewed."""
    end = time.monotonic() + 60
    while rig.state_of(job_id) is JobState.IN_REVIEW:
        assert time.monotonic() < end, (schedule(rig, job_id), runner.errors())
        clock.advance(3600 if schedule(rig, job_id).running is None else 0)
        poll(rig, runner, clock)
        time.sleep(0.05)


def test_a_stage_past_its_deadline_stops_a_cli_that_ignores_sigterm_before_the_worker_kills_it(rrig: Rig, staged: Any):
    """The default grace: SIGTERM to the stage, SIGKILL 10 s later. The reviewer waits for its CLI, which ignores
    SIGTERM; both are stopped, and the run is recorded, within the stage's own time."""
    job_id, runner, clock = staged("stubborn", 10)
    tag = attempt_tag(rrig, job_id)
    assert len(tagged_processes(REVIEW_TAG_ENV, tag)) == 2       # the reviewer and its CLI
    clock.advance(125)
    started = time.monotonic()
    poll(rrig, runner, clock)                                    # the Worker stops the stage and settles it
    spent = time.monotonic() - started
    assert runner.handles[0].wait(timeout=30) == 0, f"the Worker had to kill the stage ({spent:.1f} s)"
    assert spent < 10 and runs_of(rrig, job_id) == [("cancelled", False)], runner.errors()
    assert not tagged_processes(REVIEW_TAG_ENV, tag) and record_of(run_dir_of(rrig, job_id))["state"] == "confirmed"
    stopped = events_of(rrig, "integration-stage-stopped", job_id)
    assert [event["survivors"] for event in stopped] == [[]] and schedule(rrig, job_id).last["cause"] == "deadline"
    assert len(of_kind(rrig, job_id, "review-attempt")) == 1 and not runner.errors()       # no other reviewer started


@pytest.mark.parametrize("how", ["gives-up", "is-killed"])
def test_a_stage_that_cannot_stop_its_reviewer_hands_the_stop_over(rrig: Rig, staged: Any, launchers: Any,
                                                                   signals: Signals, how: str):
    """In the stage process every signal is lost, or the first one never returns (so the Worker kills the stage). Then:
    the slot stays taken while the reviewer lives, the Worker stops it at the attempt's deadline, and the next review
    records the attempt as what it was — cancelled — before it starts another."""
    grace = 10 if how == "gives-up" else 2
    signals.lost, stage_pid = None, os.getpid()
    if how == "is-killed":
        signals.before = lambda: time.sleep(600) if os.getpid() != stage_pid else None
    job_id, runner, clock = staged("deaf", grace)
    signals.lost, signals.before = set(), lambda: None           # the Worker's own signals arrive
    tag = attempt_tag(rrig, job_id)
    clock.advance(125)
    report = poll(rrig, runner, clock)
    assert runner.handles[0].wait(timeout=30) == (0 if how == "gives-up" else -signal.SIGKILL)
    assert tagged_processes(REVIEW_TAG_ENV, tag) and runs_of(rrig, job_id) == [], runner.errors()
    record = record_of(run_dir_of(rrig, job_id))
    assert (record["cause"], record["state"]) == ("cancelled", "unconfirmed" if how == "gives-up" else "stopping")
    assert report.busy and execution_owner(rrig.store)[0] == "running" and not report.started
    if how == "gives-up":
        assert [stage_outcome for _stage, _job, stage_outcome in stage_answers(runner)] == [UNRESOLVED]
    clock.advance(10 * 86400)                                    # past the attempt's deadline
    settle(rrig, runner, clock, job_id)
    assert not tagged_processes(REVIEW_TAG_ENV, tag) and runs_of(rrig, job_id) == []
    runner.launcher = launchers("pass")                          # the next attempt's reviewer answers
    until_reviewed(rrig, runner, clock, job_id)
    assert rrig.state_of(job_id) is JobState.AWAITING_MERGE_APPROVAL, runner.errors()
    assert runs_of(rrig, job_id) == [("cancelled", False), ("ok", True)]
    assert len(of_kind(rrig, job_id, "review-attempt")) == 2 and not runner.errors()


def stage_answers(runner: SignalledStages) -> list[tuple[str, str, str]]:
    """What each ended stage printed (its --json answer is in its log: the stage ran in another process)."""
    answers = []
    for call in runner.calls:
        log = runner.rig.state / "logs" / call["log"]
        if log.exists():
            answers.append((call["stage"], call["job"], json.loads(log.read_text(encoding="utf-8")).get("outcome", "")))
    return answers


# -- R3: known processes are not forgotten, new ones are found, others are left alone ----------------------------------

def attempt_in(folder: Path, tag: str) -> dict[str, Any]:
    run_dir = folder / tag.replace("review-", "attempt-")
    run_dir.mkdir(exist_ok=True)
    return {**attempt_of(tag), "run_dir": str(run_dir)}


def test_a_process_seen_once_counts_until_it_has_ended_whatever_later_scans_find(
        tag: str, children: Any, signals: Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The stop finds a tagged process it cannot end; every scan after that finds nothing."""
    left = children(IGNORES_SIGTERM, tag=tag)
    signals.lost = {left.pid}
    real, found = review_process.tagged_processes, []

    def scan(name: str, value: str) -> list[int]:
        if any(pid == left.pid for pid, _number, _at in signals.sent):       # after the first signal: nothing
            return []
        found.append(real(name, value))
        return found[-1]
    monkeypatch.setattr(review_process, "tagged_processes", scan)
    process, _polls = waiter(tag, stop=True, grace=2)
    with pytest.raises(CoordinatorError, match=rf"\[{left.pid}\].*not confirmed"):
        process.wait("int-1", attempt_in(tmp_path, tag))
    assert [left.pid] in found and alive(left)
    record = record_of(tmp_path / tag.replace("review-", "attempt-"))
    assert record["state"] == "unconfirmed" and [entry["pid"] for entry in record["processes"]] == [left.pid]


@pytest.mark.parametrize("empty", [1, 2])
def test_a_descendant_that_becomes_visible_after_an_empty_scan_is_stopped_too(
        tag: str, children: Any, signals: Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty: int):
    """The reviewer has ended; the process it left cannot be found by the first scans (it is just starting). It is on
    record, too, before it gets a signal."""
    own, left = children(SLEEPS), children(SLEEPS, tag=tag)
    real, blind = review_process.tagged_processes, []

    def scan(name: str, value: str) -> list[int]:
        if alive_or_unreaped(own):
            return []
        blind.append(1)
        return [] if len(blind) <= empty else real(name, value)
    monkeypatch.setattr(review_process, "tagged_processes", scan)
    attempt = attempt_in(tmp_path, tag)
    run_dir, on_record = Path(attempt["run_dir"]), []
    signals.before = lambda: on_record.append([entry["pid"] for entry in record_of(run_dir)["processes"]])
    process, _polls = waiter(tag, own, stop=True, grace=10)
    assert process.wait("int-1", attempt) == "cancelled"
    assert on_record == [[own.pid], [own.pid, left.pid]]
    assert left.wait(timeout=10) == -signal.SIGTERM and not process.handles
    record = record_of(tmp_path / tag.replace("review-", "attempt-"))
    assert record["state"] == "confirmed" and {entry["pid"] for entry in record["processes"]} == {own.pid, left.pid}


def test_our_reviewer_is_told_first_and_each_process_once(tag: str, children: Any, signals: Signals,
                                                          monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """It has time to stop its CLI itself and to write its result; only once it has ended the CLI is told. It ends when
    the test lets it, some passes after it was told, and the stop's clock stands still: no time decides anything."""
    release, real, looks, at_signal = tmp_path / "release", integration_review_process.attempt_processes, [], []
    own, cli = children(ENDS_WHEN_RELEASED, str(release), tag=tag), children(SLEEPS, tag=tag)
    signals.before = lambda: at_signal.append("runs" if own.returncode is None and alive(own) else "has ended")

    def scan(running: Any) -> Any:
        looks.extend([1] if signals.sent else [])
        if len(looks) == 5:
            release.touch()
        return real(running)
    monkeypatch.setattr(integration_review_process, "attempt_processes", scan)
    monkeypatch.setattr(integration_review_process, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: 0.0}))
    process, _polls = waiter(tag, own, stop=True, grace=10)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert (own.returncode, cli.wait(timeout=10)) == (7, -signal.SIGTERM)
    assert [sent[:2] for sent in signals.sent] == [(own.pid, signal.SIGTERM), (cli.pid, signal.SIGTERM)]
    assert at_signal == ["runs", "has ended"]                    # our reviewer, at the signal to it and to the CLI


def test_a_process_that_could_not_be_verified_once_is_told_as_soon_as_it_can(
        tag: str, children: Any, signals: Signals, monkeypatch: pytest.MonkeyPatch):
    """Its environment cannot be read right before the first signal (it execs): it still gets SIGTERM, not only SIGKILL
    at the end of its time."""
    ours, real, looks = children(SLEEPS, tag=tag), review_process.tagged_processes, []

    def scan(name: str, value: str) -> list[int]:
        looks.append(1)
        return [] if len(looks) == 3 else real(name, value)       # wait's scan, the stop's, the check before the signal
    monkeypatch.setattr(review_process, "tagged_processes", scan)
    process, _polls = waiter(tag, stop=True, grace=10)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert ours.wait(timeout=10) == -signal.SIGTERM
    assert [number for _pid, number, _at in signals.sent] == [signal.SIGTERM]


def test_an_orphaned_cli_is_stopped_and_the_attempt_has_ended(tag: str, children: Any, monkeypatch: pytest.MonkeyPatch):
    cli, real = children(SLEEPS, tag=tag), review_process.attempt_processes
    monkeypatch.setattr(integration_review_process, "attempt_processes",
                        lambda running: ("orphaned" if real(running)[1] else "gone", real(running)[1]))
    process, _polls = waiter(tag)
    assert process.wait("int-1", attempt_of(tag)) is None
    assert cli.wait(timeout=10) == -signal.SIGTERM


def test_a_signal_is_sent_only_to_the_process_that_was_identified(tag: str, children: Any, signals: Signals,
                                                                  monkeypatch: pytest.MonkeyPatch):
    ours, other = children(SLEEPS, tag=tag), children(SLEEPS)
    process, _polls = waiter(tag)
    known, unknown = ProcessIdentity.of_pid(ours.pid), ProcessIdentity.of_pid(other.pid)
    assert known is not None and unknown is not None
    before = dataclasses.replace(known, start_ticks=known.start_ticks - 1)       # the PID's previous process
    gone = dataclasses.replace(known, pid=2 ** 22 + 1)
    descriptors = len(os.listdir("/proc/self/fd"))
    for identity, answer in ((before, False), (unknown, False), (gone, False), (known, True)):
        assert process._tell(identity, signal.SIGTERM, None, {"tag": tag}) is answer
    assert [pid for pid, _number, _at in signals.sent] == [ours.pid] and alive(other)

    def ended_meanwhile(_descriptor: int, _number: int) -> None:
        raise ProcessLookupError
    monkeypatch.setattr(signal, "pidfd_send_signal", ended_meanwhile)
    assert process._tell(unknown, signal.SIGTERM, other, {"tag": tag}) is False     # (it is ours by its handle here)
    assert len(os.listdir("/proc/self/fd")) == descriptors


def alive_or_unreaped(child: subprocess.Popen) -> bool:
    return child.returncode is None


def test_a_process_whose_tag_is_not_confirmed_is_never_signalled_but_counts(
        tag: str, children: Any, signals: Signals, monkeypatch: pytest.MonkeyPatch):
    """A scan names a process, and the check right before the signal does not confirm it: its PID may be another's."""
    other, answers = children(SLEEPS), []

    def scan(_name: str, _value: str) -> list[int]:
        answers.append(1)
        return [other.pid] if len(answers) % 2 == 0 or len(answers) == 1 else []
    monkeypatch.setattr(review_process, "tagged_processes", scan)
    process, _polls = waiter(tag, stop=True, grace=2)
    with pytest.raises(CoordinatorError, match="not confirmed"):
        process.wait("int-1", attempt_of(tag))
    assert alive(other) and not signals.sent


def test_a_recorded_pid_that_now_is_another_process_neither_counts_nor_is_signalled(tag: str, children: Any,
                                                                                    signals: Signals, tmp_path: Path):
    other = children(SLEEPS)
    before = {**ProcessIdentity.of_pid(other.pid).to_dict(), "start_ticks": 1}
    attempt = attempt_in(tmp_path, tag)
    (Path(attempt["run_dir"]) / RECORD).write_text(sealed(tag=tag, processes=[before]), encoding="utf-8")
    process, _polls = waiter(tag)
    assert process.wait("int-1", attempt) == "cancelled"
    assert alive(other) and not signals.sent and record_of(Path(attempt["run_dir"]))["state"] == "confirmed"
