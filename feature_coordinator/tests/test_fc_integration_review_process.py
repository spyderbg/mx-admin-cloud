"""Issue #134: when an integration review attempt has ended, and how its processes are stopped —
integration_review_process.AttemptProcess.wait, and what integration_review reports of it.

The defect: a process just started cannot be found by its tag for a moment (`/proc/<pid>/environ` is empty while it
execs), and `wait` took one scan without a tagged process for the end of the attempt, although its own process ran.

Nothing here depends on hitting that moment. The scan is scripted (attempt_processes is replaced: `gone` first, then
the real scan), or the process carries no tag at all, which no scan can ever find; a reviewer that must be alive is held
at its gate (fc_fake_integration_reviewer.py `gate:<mode>`). Every wait is bounded: after LIMIT polls, or SECONDS for a
whole review, the test fails instead of waiting for the attempt's deadline. Processes are real, short-lived and tagged
uniquely; no model, no network, no production Worker."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import

from __future__ import annotations

import contextlib
import dataclasses
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest

from feature_coordinator import integration_review_process
from feature_coordinator.config import default_config
from feature_coordinator.errors import CoordinatorError
from feature_coordinator.integration import JobState, abort_job
from feature_coordinator.integration_review_process import AttemptProcess
from feature_coordinator.integration_schema import parse_record_time
from feature_coordinator.locks import LockSet
from feature_coordinator.review_process import REVIEW_TAG_ENV, attempt_processes
from feature_coordinator.supervisor import kill_tagged, tagged_processes

from fc_integration_rig import OPERATOR, Rig, github_origin, origin
from test_fc_integration_review import launchers, of_kind, review, reviewer, rrig, validated_job, with_review
from test_fc_integration_validate import key, rig, seeded, tracker

LIMIT, SECONDS = 100, 30.0
STOP_LIMIT = 200                 # passes of one stop (bounded_stop)
DEADLINE = "2030-01-01T00:00:00Z"
DEADLINE_AT = parse_record_time(DEADLINE, "deadline").timestamp()
CANDIDATE = {"evidence": "cand-0001"}
STATE = Path("/nonexistent")     # the state directory of `waiter`'s commands (bounded_stop)
NOBODY = 2 ** 22 + 1     # above the kernel's largest possible PID (PID_MAX_LIMIT): never a process

# -- real processes: each prints `ready` once its signal handling is in place ---------------------------------------
SLEEPS = "import time\nprint('ready', flush=True)\ntime.sleep(120)"
IGNORES_SIGTERM = f"import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n{SLEEPS}"
ENDS_ITSELF = f"""import signal, sys, time
def stopped(*_args):
    time.sleep(0.3)
    sys.exit(7)
signal.signal(signal.SIGTERM, stopped)
{SLEEPS}"""
# On SIGTERM it starts one more process with the attempt's tag, waits until that one can be found, and ends.
STARTS_ANOTHER = f"""import os, signal, subprocess, sys, time
def stopped(*_args):
    other = subprocess.Popen([sys.executable, "-I", "-S", "-c", {SLEEPS!r}], stdout=subprocess.PIPE,
                             env=dict(os.environ, {REVIEW_TAG_ENV}=sys.argv[2]), start_new_session=True)
    other.stdout.readline()
    with open(sys.argv[1], "w", encoding="ascii") as out:
        out.write(str(other.pid))
    sys.exit(0)
signal.signal(signal.SIGTERM, stopped)
{SLEEPS}"""


@pytest.fixture
def tag() -> Iterator[str]:
    name = f"review-{uuid.uuid4().hex[:16]}"
    yield name
    kill_tagged(REVIEW_TAG_ENV, name)


@pytest.fixture
def children() -> Iterator[Callable[..., subprocess.Popen]]:
    """Starts a real process; without a tag no scan can find it."""
    started: list[subprocess.Popen] = []

    def start(code: str, *args: str, tag: str = "") -> subprocess.Popen:
        env = {"PATH": os.environ["PATH"], **({REVIEW_TAG_ENV: tag} if tag else {})}
        child = subprocess.Popen([sys.executable, "-I", "-S", "-c", code, *args], env=env, stdin=subprocess.DEVNULL,  # pylint: disable=consider-using-with
                                 stdout=subprocess.PIPE, start_new_session=True)
        started.append(child)
        assert child.stdout is not None and child.stdout.readline() == b"ready\n"
        return child
    yield start
    for child in started:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            child.kill()
            child.wait(timeout=10)
        if child.stdout is not None:
            child.stdout.close()


class Handle:  # pylint: disable=too-few-public-methods
    """A scripted process handle: what its successive polls answer (the last answer repeats)."""

    def __init__(self, *polls: int | None, pid: int = NOBODY) -> None:
        self.polls, self.pid = list(polls), pid

    def poll(self) -> int | None:
        return self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]


class Scans:  # pylint: disable=too-few-public-methods
    """Stands in for attempt_processes: the scripted answers in order, the last one repeated (*then*: the real scan
    instead, once the script is used up)."""

    def __init__(self, *answers: str, then: Callable[[Any], tuple[str, list[int]]] | None = None) -> None:
        self.answers, self.then, self.count = list(answers), then, 0

    def __call__(self, running: Any) -> tuple[str, list[int]]:
        self.count += 1
        if self.then is not None and not self.answers:
            return self.then(running)
        answer = self.answers.pop(0) if len(self.answers) > 1 or self.then is not None else self.answers[0]
        return answer, [NOBODY] if answer == "running" else []


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Scans]:
    def script(*answers: str, then: Any = None) -> Scans:
        made = Scans(*answers, then=then)
        monkeypatch.setattr(integration_review_process, "attempt_processes", made)
        return made
    return script


def attempt_of(tag: str, number: int = 1) -> dict[str, Any]:
    return {"kind": "review-attempt", "id": f"rva-{number:04d}", "tag": tag, "deadline": DEADLINE,
            "candidate": CANDIDATE["evidence"], "run_dir": "/nonexistent"}


def job_of(*attempts: dict[str, Any], state: JobState = JobState.IN_REVIEW) -> Any:
    """What `wait` reads of a job: its state and its review attempts."""
    return SimpleNamespace(state=state, candidate=CANDIDATE, evidence=list(attempts))


@pytest.fixture(autouse=True)
def bounded_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A stop that never ends fails by the number of its passes (no clock), as the waiting does.

    A correct stop makes at most 163 passes. After each one it pauses for STOP_POLL_SECONDS (0.05 s), and its budget is
    at most 8 s (stop_budget), so at most 160 pauses fit in. The next pass finds the budget over and gives up if
    something is left; if nothing is, EMPTY_SCANS (3) passes confirm the end. A pass that takes long only makes them
    fewer. (164 with FakeTime, where 160 times 0.05 adds up to just below 8.)"""
    monkeypatch.setattr(sys.modules[__name__], "STATE", tmp_path / "review-state")
    record = getattr(integration_review_process, "Termination", None)
    if record is None:                                # (the code before the fix has no such record)
        return
    real, passes = record.living, []

    def living(self: Any) -> Any:
        passes.extend([self] if self.state in ("stopping", "unconfirmed") else [])     # (`waiter` limits the waiting)
        assert sum(stop is self for stop in passes) <= STOP_LIMIT, "the attempt's end is waited for without an end"
        return real(self)
    monkeypatch.setattr(record, "living", living)


def waiter(tag: str, handle: Any = None, *, wall: float = DEADLINE_AT - 60, stop: bool = False,
           job: Any = None, grace: int = 1) -> tuple[AttemptProcess, list[str]]:
    """The waiting side of the attempt *tag* (its own process: *handle*; None: a recovered attempt), and its polls."""
    polls: list[str] = []

    def fault(name: str) -> None:
        polls.append(name)
        assert len(polls) <= LIMIT, "the attempt is waited for without an end"
    config = default_config()
    config = dataclasses.replace(config, runtime=dataclasses.replace(config.runtime, terminate_grace_seconds=grace))
    current = job or job_of(attempt_of(tag))
    jobs: Any = SimpleNamespace(load=lambda _job_id: current,
                                store=SimpleNamespace(root=STATE, locks=LockSet(STATE / "locks")))
    process = AttemptProcess(config, jobs, start=None, wall=lambda: wall, stop=lambda: stop, fault=fault,
                             poll_seconds=0)
    if handle is not None:
        process.handles[tag] = handle
    return process, polls


def alive(child: subprocess.Popen) -> bool:
    """It runs (asked without reaping it)."""
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None


# -- when an attempt has ended ------------------------------------------------------------------------------------

def test_a_live_process_that_a_scan_misses_is_still_waited_for(tag: str, scans: Any):
    seen = scans("gone", "running", "gone")
    process, polls = waiter(tag, Handle(None, None, 0))
    assert process.wait("int-1", attempt_of(tag)) is None
    assert seen.count == 3 and len(polls) == 2      # it ended when its process had ended, not at the first scan
    assert not process.handles


def test_a_process_that_ended_before_the_first_look_ends_the_attempt_at_once(tag: str, scans: Any):
    seen = scans("gone")
    process, polls = waiter(tag, Handle(3))
    assert process.wait("int-1", attempt_of(tag)) is None
    assert seen.count == 1 and not polls and not process.handles


def test_a_process_that_ends_between_the_look_and_the_scan_costs_one_more_poll_and_is_reaped(tag: str, scans: Any):
    seen = scans("gone")
    process, polls = waiter(tag, Handle(None, 0))
    assert process.wait("int-1", attempt_of(tag)) is None
    assert seen.count == 2 and len(polls) == 1 and not process.handles


@pytest.mark.parametrize("answers", [("gone",), ("running", "running", "gone")])
def test_a_recovered_attempt_without_a_handle_ends_by_its_tag_alone(tag: str, scans: Any, answers: tuple[str, ...]):
    seen = scans(*answers)
    process, polls = waiter(tag)
    assert process.wait("int-1", attempt_of(tag)) is None
    assert seen.count == len(answers) and len(polls) == len(answers) - 1


def test_a_cli_that_outlives_its_reviewer_is_still_waited_for_by_its_tag(tag: str, scans: Any):
    seen = scans("running", "running", "gone")
    process, _polls = waiter(tag, Handle(0))
    assert process.wait("int-1", attempt_of(tag)) is None
    assert seen.count == 3 and not process.handles


# -- a process no scan ever finds: still bounded, stopped and reaped ------------------------------------------------

def aborted(tag: str) -> Any:
    return job_of(attempt_of(tag), state=JobState.ABORTED)


def superseded(tag: str) -> Any:
    return job_of(attempt_of(tag), attempt_of(f"{tag}-next", 2))


@pytest.mark.parametrize("why, options", [
    ("deadline", {"wall": DEADLINE_AT}),               # at the deadline exactly, not only after it
    ("cancelled", {"stop": True}),
    ("meanwhile", {"job": aborted}),
    ("meanwhile", {"job": superseded}),
], ids=["deadline", "cancelled", "aborted", "superseded"])
def test_a_process_no_scan_finds_is_stopped_and_reaped(tag: str, children: Any, why: str, options: dict[str, Any]):
    child = children(SLEEPS)
    if "job" in options:
        options = {"job": options["job"](tag)}
    process, _polls = waiter(tag, child, **options)
    assert process.wait("int-1", attempt_of(tag)) == why
    assert child.returncode == -signal.SIGTERM and not process.handles


def test_a_process_no_scan_finds_that_ignores_sigterm_is_killed(tag: str, children: Any):
    child = children(IGNORES_SIGTERM)
    process, _polls = waiter(tag, child, stop=True)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert child.returncode == -signal.SIGKILL and not process.handles


def test_a_process_no_scan_finds_gets_its_time_to_end_by_itself(tag: str, children: Any):
    child = children(ENDS_ITSELF)
    process, _polls = waiter(tag, child, stop=True, grace=5)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert child.returncode == 7 and not process.handles


# -- stopping: what the attempt started, all of it, and nothing else ------------------------------------------------

@pytest.mark.parametrize("found", [True, False], ids=["found-by-the-scan", "missed-by-the-scan"])
def test_a_descendant_that_appears_while_the_reviewer_is_stopped_is_stopped_too(tag: str, children: Any,
                                                                                tmp_path: Path, found: bool):
    """The reviewer is alone when `wait` scans; it starts its CLI only when it is told to stop. A sweep made before the
    reviewer has ended finds nothing of it — and nothing at all when the scan misses the reviewer too."""
    started = tmp_path / "descendant"
    child = children(STARTS_ANOTHER, str(started), tag, tag=tag if found else "")
    assert tagged_processes(REVIEW_TAG_ENV, tag) == ([child.pid] if found else [])
    process, _polls = waiter(tag, child, stop=True, grace=5)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert child.returncode == 0 and int(started.read_text(encoding="ascii")) > 0      # it did start one
    assert not tagged_processes(REVIEW_TAG_ENV, tag) and not process.handles


def test_a_descendant_that_appears_while_the_tagged_processes_are_stopped_is_stopped_too(tag: str, children: Any,
                                                                                         tmp_path: Path):
    started = tmp_path / "descendant"
    children(STARTS_ANOTHER, str(started), tag, tag=tag)       # a CLI without its reviewer: a recovered attempt
    process, _polls = waiter(tag, stop=True, grace=5)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert int(started.read_text(encoding="ascii")) > 0
    assert not tagged_processes(REVIEW_TAG_ENV, tag)


def test_a_recovered_attempt_past_its_deadline_is_stopped_by_its_tag_only(tag: str, children: Any):
    ours, other = children(SLEEPS, tag=tag), children(SLEEPS)
    process, _polls = waiter(tag, wall=DEADLINE_AT + 1)
    assert process.wait("int-1", attempt_of(tag)) == "deadline"
    assert ours.wait(timeout=10) == -signal.SIGTERM and alive(other)


def test_a_pid_that_is_no_longer_our_process_is_never_signalled(tag: str, children: Any):
    """The handle reports the end between the look and the stop; its PID belongs to an unrelated process by then."""
    other = children(SLEEPS)
    process, _polls = waiter(tag, Handle(None, 0, pid=other.pid), stop=True)
    assert process.wait("int-1", attempt_of(tag)) == "cancelled"
    assert alive(other) and not process.handles


# -- a stop that is not confirmed: the handle is kept and the processes are named (the rest of the contract is in
#    test_fc_integration_review_termination.py) ---------------------------------------------------------------------

@pytest.mark.parametrize("scan, owned", [("gone", True), ("running", False)], ids=["own-process", "tagged-process"])
def test_a_process_whose_end_is_not_confirmed_is_named_and_its_handle_kept(tag: str, scans: Any, scan: str,
                                                                           owned: bool):
    scans(scan)
    handle = Handle(None) if owned else None
    process, _polls = waiter(tag, handle, stop=True)
    with pytest.raises(CoordinatorError, match=str(NOBODY)):
        process.wait("int-1", attempt_of(tag))
    assert process.handles == ({tag: handle} if owned else {})     # never dropped without its end being known


# -- the whole review, with real reviewer processes -----------------------------------------------------------------

def within(seconds: float = SECONDS) -> Callable[[], bool]:
    """A stop signal after *seconds*: a review that would wait on is cancelled (and its test fails)."""
    end = time.monotonic() + seconds
    return lambda: time.monotonic() >= end


def open_gate(running: Any) -> None:
    (Path(running["run_dir"]) / "gate").touch()


@pytest.mark.parametrize("blind", [False, True], ids=["first-scan", "every-scan"])
def test_a_reviewer_the_scan_misses_is_waited_for_and_its_answer_decides(rrig: Rig, launchers: Any, scans: Any,
                                                                         blind: bool):
    """Issue #134 end to end: the reviewer is held at its gate, so it certainly runs when the first scan misses it."""
    job = validated_job(rrig)
    launcher = launchers("gate:pass")
    running_when_missed: list[bool] = []

    def scan(running: Any) -> tuple[str, list[int]]:
        if not running_when_missed:
            running_when_missed.append(alive(launcher.handles[0]))
            return "gone", []
        open_gate(running)
        return ("gone", []) if blind else attempt_processes(running)
    scans(then=scan)
    engine = reviewer(rrig, launcher, stop=within())
    report = engine.run(job.job_id, apply=True)
    assert running_when_missed == [True]
    assert report.outcome == "reviewed" and report.reviewer_runs == 1, (report.outcome, report.reasons)
    assert [r["status"] for r in of_kind(rrig, job.job_id, "review-run")] == ["ok"]
    assert len(launcher.calls) == 1 and launcher.handles[0].returncode == 0 and not engine.process.handles


@pytest.mark.parametrize("mode, outcome, status, counted", [("crash", "error", "interrupted", True),
                                                            ("nolaunch", "reviewer-unavailable", "not-started", False)])
def test_a_reviewer_the_first_scan_misses_that_then_fails_is_recorded_as_it_ended(  # pylint: disable=too-many-arguments
        rrig: Rig, launchers: Any, scans: Any, mode: str, outcome: str, status: str, counted: bool):
    job = validated_job(with_review(rrig, max_attempts=1))
    launcher = launchers(f"gate:{mode}")
    missed: list[bool] = []

    def scan(running: Any) -> tuple[str, list[int]]:
        if not missed:
            missed.append(alive(launcher.handles[0]))
            return "gone", []
        open_gate(running)
        return attempt_processes(running)
    scans(then=scan)
    report = review(rrig, job.job_id, launcher, stop=within())
    assert missed == [True] and report.outcome == outcome, (report.outcome, report.reasons)
    assert [(r["status"], r["counted"]) for r in of_kind(rrig, job.job_id, "review-run")] == [(status, counted)]
    assert len(launcher.calls) == 1 and launcher.handles[0].returncode == 3        # it ended by itself, and only once


@pytest.mark.parametrize("mode, outcome, status", [("pass", "reviewed", "ok"), ("crash", "error", "interrupted"),
                                                   ("nolaunch", "reviewer-unavailable", "not-started")])
def test_a_reviewer_that_ended_before_the_first_scan_is_judged_by_its_files_at_once(  # pylint: disable=too-many-arguments
        rrig: Rig, launchers: Any, scans: Any, mode: str, outcome: str, status: str):
    job = validated_job(with_review(rrig, max_attempts=1))
    launcher = launchers(mode)

    def start(*args: Any) -> subprocess.Popen:
        handle = launcher(*args)
        os.waitid(os.P_PID, handle.pid, os.WEXITED | os.WNOWAIT)       # it has ended; nobody has reaped it yet
        return handle
    seen = scans(then=attempt_processes)
    report = review(rrig, job.job_id, start, stop=within())
    assert report.outcome == outcome, (report.outcome, report.reasons)
    assert [r["status"] for r in of_kind(rrig, job.job_id, "review-run")] == [status]
    assert seen.count == 1 and len(launcher.calls) == 1


class Unconfirmed:  # pylint: disable=too-few-public-methods
    """The handle of a reviewer whose end is never reported."""

    def __init__(self, child: subprocess.Popen) -> None:
        self.pid = child.pid

    def poll(self) -> None:
        return None


@pytest.mark.parametrize("aborted_job", [False, True], ids=["cancelled", "aborted"])
def test_the_report_names_a_reviewer_process_whose_end_is_not_confirmed(rrig: Rig, launchers: Any, scans: Any,
                                                                        aborted_job: bool):
    job = validated_job(rrig)
    launcher = launchers("hang")
    limit, stop = within(), {"on": False}

    def scan(running: Any) -> tuple[str, list[int]]:
        if (Path(running["run_dir"]) / "stdout.jsonl").exists() and not stop["on"]:      # the reviewer runs now
            stop["on"] = True
            if aborted_job:
                abort_job(rrig.jobs, job.job_id, "operator stops the review", actor=OPERATOR, apply=True)
        return attempt_processes(running)
    scans(then=scan)
    report = review(rrig, job.job_id, lambda *args: Unconfirmed(launcher(*args)),
                    stop=lambda: limit() or (stop["on"] and not aborted_job))
    assert report.outcome == "termination-unresolved" and not report.ok, (report.outcome, report.reasons)
    assert len(report.reasons) == 1 and "rva-" in report.reasons[0]
    assert str(launcher.handles[0].pid) in report.reasons[0] and of_kind(rrig, job.job_id, "review-run") == []


def test_the_report_names_nothing_when_the_reviewer_was_stopped(rrig: Rig, launchers: Any, scans: Any):
    job = validated_job(rrig)
    launcher = launchers("hang")
    limit, stop = within(), {"on": False}

    def scan(running: Any) -> tuple[str, list[int]]:
        stop["on"] = (Path(running["run_dir"]) / "stdout.jsonl").exists()
        return attempt_processes(running)
    scans(then=scan)
    report = review(rrig, job.job_id, launcher, stop=lambda: limit() or stop["on"])
    assert report.outcome == "cancelled", (report.outcome, report.reasons)
    assert not [r for r in report.reasons if "not confirmed" in r]
    assert launcher.handles[0].returncode is not None and not tagged_processes(REVIEW_TAG_ENV, launcher.tags[0])
