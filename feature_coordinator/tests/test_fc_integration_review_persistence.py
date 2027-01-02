"""Issue #134, review of PR #135 (R4): the record of an attempt's processes when it cannot be written, is not complete
or cannot be read, and when the command that waits for the reviewer or stops it dies.

The fault of the first cases is real: the attempt's run directory takes no new file (mode 0555) from the moment its
reviewer has answered. Its command gets SIGTERM, is held before its first signal and is killed there with SIGKILL, as
the Worker does. The reviewer (`lingers:pass`: it has written a valid answer and does not end) lives, and nothing has
stopped it. Every wait is bounded; no model, no network, no production Worker."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import,too-many-arguments
# pylint: disable=too-many-positional-arguments,protected-access

from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import time
from pathlib import Path

import pytest

from feature_coordinator.errors import SimulatedCrash
from feature_coordinator.integration import abort_job
from feature_coordinator.integration_review_process import RECORD_BYTES, AttemptProcess, Termination, \
    UnconfirmedTermination, is_watched, unresolved_stop
from feature_coordinator.locks import ProcessIdentity
from feature_coordinator.review_process import REVIEW_TAG_ENV
from feature_coordinator.supervisor import kill_tagged

from fc_integration_rig import OPERATOR, github_origin, origin
from fc_integration_review_commands import commands
from fc_integration_worker_rig import wait_for
from test_fc_integration_review import launchers, of_kind, review, reviewer, rrig, validated_job
from test_fc_integration_review_process import SLEEPS, bounded_stop, children, tag, waiter, within
from test_fc_integration_review_termination import RECORD, UNRESOLVED, attempt_in, ready, record_of, run_dir_of, \
    runs_of, second_job, signals, with_grace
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


# -- a record that cannot be written, is not complete or cannot be read ---------------------------------------------

def test_a_record_that_was_not_written_completely_is_never_taken_for_one(tmp_path, tag):
    """Overwriting is not atomic. Whatever part of the new text is there, the record is the old one, the new one or
    none."""
    texts = {}
    for state, cause in (("running", ""), ("stopping", "cancelled")):
        record = Termination(tmp_path, "rva-0001", tag, cause, requested_at="2030-01-01T00:00:00Z")
        assert record.save(state) == ""
        texts[state] = (tmp_path / RECORD).read_bytes()
    old, new = texts["running"], texts["stopping"]
    assert len(old) == len(new) == RECORD_BYTES
    found = set()
    for cut in [*range(0, 700), 2000, RECORD_BYTES]:
        (tmp_path / RECORD).write_bytes(new[:cut] + old[cut:])
        try:
            read = Termination.read(tmp_path, tag)
            found.add((read.state, read.cause))
        except UnconfirmedTermination:
            found.add(None)
    assert found == {("running", ""), ("stopping", "cancelled"), None}


def test_two_records_of_the_same_length_are_never_mixed(tmp_path, tag):
    """Then every part of the new text gives a readable record: only the digest tells that it is none."""
    texts = {}
    for cause, pid in (("deadline", 111111), ("orphaned", 222222)):
        record = Termination(tmp_path, "rva-0001", tag, cause, processes=[ProcessIdentity(pid, 7, "boot")],
                             requested_at="2030-01-01T00:00:00Z")
        assert record.save("stopping") == ""
        texts[cause] = (tmp_path / RECORD).read_bytes()
    old, new, found = texts["deadline"], texts["orphaned"], set()
    for cut in range(len(old.rstrip()) + 1):
        (tmp_path / RECORD).write_bytes(new[:cut] + old[cut:])
        assert json.loads((tmp_path / RECORD).read_text(encoding="utf-8"))["tag"] == tag
        try:
            read = Termination.read(tmp_path, tag)
            found.add((read.cause, read.processes[0].pid))
        except UnconfirmedTermination:
            found.add(None)
    assert found == {("deadline", 111111), ("orphaned", 222222), None}


def test_a_record_that_was_written_counts_also_if_it_cannot_be_kept_open(tmp_path, tag, monkeypatch):
    """Only the second way to write is lost then; what prepares a start needs both."""
    record, opened = Termination(tmp_path, "rva-0001", tag, "cancelled"), os.open

    def failing(path, *args, **kwargs):
        if str(path).endswith(f"/{RECORD}"):
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE), path)
        return opened(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", failing)
        assert record.save("stopping") == "" and Termination.read(tmp_path, tag).state == "stopping"
        assert record.save("starting") != ""


def test_an_end_is_never_written_over_an_older_record(tmp_path, tag):
    record = Termination(tmp_path, "rva-0001", tag, "cancelled")
    assert record.save("stopping") == ""
    tmp_path.chmod(0o555)
    try:
        assert "could not be recorded" in record.save("confirmed") and record.unsaved
        assert record_of(tmp_path)["state"] == "stopping"
        assert record.save("unconfirmed") == "" and record_of(tmp_path)["state"] == "unconfirmed"      # (this blocks)
    finally:
        tmp_path.chmod(0o755)


@pytest.mark.parametrize("fault", ["no-new-file", "not-opened", "not-durable", "not-watched"])
def test_no_reviewer_starts_if_its_record_cannot_be_prepared(rrig, launchers, monkeypatch, fault):
    job_id, launcher, write = validated_job(rrig).job_id, launchers("pass"), Path.write_text

    def write_text(path, *args, **kwargs):
        if RECORD in path.name:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))
        return write(path, *args, **kwargs)

    fsync = os.fsync

    def not_durable(descriptor):
        if os.readlink(f"/proc/self/fd/{descriptor}").endswith(f"/{RECORD}"):          # (what prepares the start)
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return fsync(descriptor)
    with monkeypatch.context() as patch:
        if fault == "no-new-file":
            patch.setattr(Path, "write_text", write_text)
        elif fault == "not-opened":
            patch.setattr(Termination, "hold", lambda _record: None)
        elif fault == "not-durable":
            patch.setattr(os, "fsync", not_durable)
        else:
            patch.setattr(Termination, "watch", lambda _record, **_patience: False)
        report = review(rrig, job_id, launcher, stop=within())
    assert (report.outcome, runs_of(rrig, job_id)) == ("reviewer-unavailable", [("not-started", False)])
    assert "without a record" in report.reasons[0] and not launcher.calls
    assert review(rrig, job_id, launcher, stop=within()).outcome == "reviewed"


@pytest.mark.parametrize("short", [False, True], ids=["fails", "ends-early"])
@pytest.mark.parametrize("passes", [1, 99], ids=["once", "always"])
def test_a_stop_that_can_be_written_in_no_way_goes_on_and_still_keeps_other_jobs_out(rrig, launchers, monkeypatch,
                                                                                      passes, short):
    """Neither a new file nor the prepared one takes the record. The reviewer is stopped all the same; while it lives
    no other job starts one; the record is tried again in every pass."""
    with_grace(rrig, 6)
    job_id, launcher, write, pwrite = validated_job(rrig).job_id, launchers("lingers:pass"), Path.write_text, os.pwrite
    state, failed, looks, saved = {"stopping": False}, [], [], []

    def broken(path):
        if RECORD in str(path) and state["stopping"] and len(failed) < 2 * passes:
            failed.append(path)
            return True
        return False

    def write_text(path, *args, **kwargs):
        if broken(path):
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        return write(path, *args, **kwargs)

    def overwrite(descriptor, text, offset):
        if broken(os.readlink(f"/proc/self/fd/{descriptor}")):
            if short:
                return pwrite(descriptor, text[:150], offset)
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return pwrite(descriptor, text, offset)
    tell, save = AttemptProcess._tell, Termination.save

    def at_a_signal(self, *args):
        if not looks:
            looks.append(unresolved_stop(rrig.jobs))
        return tell(self, *args)

    def saving(record, to):
        why = save(record, to)
        saved.extend([why] if to == "stopping" else [])
        return why

    def stop():
        state["stopping"] = bool(launcher.calls) and ready("lingers:pass", Path(launcher.calls[0]["tail"][2]))
        return state["stopping"]
    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(os, "pwrite", overwrite)
    monkeypatch.setattr(AttemptProcess, "_tell", at_a_signal)
    monkeypatch.setattr(Termination, "save", saving)
    report = review(rrig, job_id, launcher, stop=stop)
    assert report.outcome == "reviewed" and launcher.handles[0].returncode is not None
    assert job_id in looks[0] and ("cannot be read" if short else "no command waits for it") in looks[0], looks
    assert saved[0] and (saved[1:2] == [""] if passes == 1 else len(saved) > 2 and all(saved)), saved
    assert record_of(run_dir_of(rrig, job_id))["state"] == "confirmed"


@pytest.mark.parametrize("closed", ["record", "run-directory", "job-directory", "all-reviews"])
def test_no_reviewer_starts_while_an_attempt_cannot_be_looked_at(rrig, launchers, tag, closed):
    run_dir = rrig.state / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
    run_dir.mkdir(parents=True)
    assert Termination(run_dir, "rva-0001", tag, "cancelled").save("confirmed") == ""     # (nothing of it lives)
    path = {"record": run_dir / RECORD, "run-directory": run_dir, "job-directory": run_dir.parent,
            "all-reviews": run_dir.parent.parent}[closed]
    job_id, launcher, mode = validated_job(rrig).job_id, launchers("pass"), path.stat().st_mode
    path.chmod(0)
    try:
        report = review(rrig, job_id, launcher, stop=within())
        assert report.outcome == UNRESOLVED and not launcher.calls and not runs_of(rrig, job_id), report.reasons
    finally:
        path.chmod(mode)
    assert review(rrig, job_id, launcher, stop=within()).outcome == "reviewed"


# -- the command that waits for a reviewer dies ---------------------------------------------------------------------

def held_and_killed(rig, commands, launcher, job_id, hold):
    command = commands(job_id, launcher, hold=hold)
    command.until("held")
    command.signal(signal.SIGKILL)
    assert command.wait() == -signal.SIGKILL
    return command


def test_an_attempt_nobody_waits_for_keeps_other_jobs_out_until_its_own_next_command(rrig, launchers, commands):
    """The command dies while it waits in the ordinary way: that its lock is free does not mean that the reviewer has
    ended. While another command waits for it again, other jobs may start theirs."""
    first, second, launcher = validated_job(rrig).job_id, second_job(rrig), launchers("pass")
    one = held_and_killed(rrig, commands, launchers("gate:pass"), first, "while-waiting")
    run_dir = run_dir_of(rrig, first)
    assert one.reviewers() and record_of(run_dir)["state"] == "running"
    report = review(rrig, second, launcher, stop=within())
    assert report.outcome == UNRESOLVED and first in report.reasons[0] and not launcher.calls, report.reasons
    two = commands(first, launchers("pass"), hold="while-waiting")
    two.until("held")
    assert unresolved_stop(rrig.jobs) == ""
    assert one.reviewers() and record_of(run_dir)["state"] == "running"
    assert review(rrig, second, launcher, stop=within()).outcome == "reviewed"
    (run_dir / "gate").touch()
    two.go()
    assert two.report()["outcome"] == "reviewed" and runs_of(rrig, first) == [("ok", True)]
    assert record_of(run_dir)["state"] == "ended"


def test_an_attempt_nobody_waits_for_stops_blocking_when_its_processes_have_ended(rrig, launchers, commands):
    first, second, launcher = validated_job(rrig).job_id, second_job(rrig), launchers("pass")
    one = held_and_killed(rrig, commands, launchers("gate:pass"), first, "while-waiting")
    assert unresolved_stop(rrig.jobs)
    (run_dir_of(rrig, first) / "gate").touch()
    wait_for(lambda: not one.reviewers(), 60)
    assert review(rrig, second, launcher, stop=within()).outcome == "reviewed"


@pytest.mark.parametrize("abort", [False, True], ids=["recovered", "aborted"])
def test_an_admitted_start_whose_command_died_blocks_until_its_job_settles_it(rrig, launchers, commands, abort):
    """Admitted, and dead before its process is on record: nobody can tell whether there is one, and no scan proves
    that there is none. The job's next command, or an abort, settles it: a reviewer process of a closed attempt refuses
    to run (attempt_problem)."""
    first, second, launcher = validated_job(rrig).job_id, second_job(rrig), launchers("pass")
    held_and_killed(rrig, commands, launchers("pass"), first, "after-admission")
    assert record_of(run_dir_of(rrig, first))["state"] == "starting"
    report = review(rrig, second, launcher, stop=within())
    assert report.outcome == UNRESOLVED and "is not known" in report.reasons[0] and not launcher.calls, report.reasons
    if abort:
        abort_job(rrig.jobs, first, "operator gives it up", actor=OPERATOR, apply=True)
    else:
        assert review(rrig, first, launchers("pass"), stop=within()).outcome == "reviewed"
        assert runs_of(rrig, first) == [("not-started", False), ("ok", True)]
    assert review(rrig, second, launcher, stop=within()).outcome == "reviewed"


def test_a_cause_that_was_lost_stays_unknown(rrig, launchers, commands, signals, monkeypatch):
    """The stop can be recorded in no way and its command is killed. The next one does not know that a stop had begun,
    nor why; when the reviewer has ended without a result it says so, and guesses no cause."""
    write, test, marks = Path.write_text, os.getpid(), rrig.state.parent

    def broken(path):
        return os.getpid() != test and RECORD in str(path) and (marks / "broken").exists()

    def write_text(path, *args, **kwargs):
        if broken(path):
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        return write(path, *args, **kwargs)
    monkeypatch.setattr(Path, "write_text", write_text)
    overwrite = Termination._overwrite
    monkeypatch.setattr(Termination, "_overwrite", lambda record, text: not broken(RECORD) and overwrite(record, text))
    job_id = validated_job(rrig).job_id
    signals.before = lambda: ((marks / f"command-{job_id}" / "stopping").touch(), time.sleep(600)) \
        if os.getpid() != test else None
    first = commands(job_id, launchers("deaf"))
    wait_for(lambda: of_kind(rrig, job_id, "review-attempt") and ready("deaf", run_dir_of(rrig, job_id)), 60)
    (marks / "broken").touch()
    first.signal(signal.SIGTERM)
    first.until("stopping")
    first.signal(signal.SIGKILL)
    first.wait()
    signals.before, run_dir = (lambda: None), run_dir_of(rrig, job_id)
    assert (record_of(run_dir)["state"], record_of(run_dir)["cause"]) == ("running", "")
    assert first.reviewers() and "no command waits for it" in unresolved_stop(rrig.jobs)
    seen = []

    def fault(name):
        if name == "while-waiting" and not seen:
            seen.append((record_of(run_dir)["state"], record_of(run_dir)["cause"]))
            kill_tagged(REVIEW_TAG_ENV, of_kind(rrig, job_id, "review-attempt")[0]["tag"])
    command = reviewer(rrig, launchers("pass"), stop=within())
    command.process.fault = fault
    command.run(job_id, apply=True)
    run = of_kind(rrig, job_id, "review-run")[0]
    assert seen == [("running", "unknown")] and record_of(run_dir)["cause"] == "unknown"
    assert run["status"] == "interrupted" and "unknown cause" in run["error"], run["error"]


def test_an_attempt_is_watched_and_on_record_before_its_process_starts(rrig, launchers):
    job_id, seen = validated_job(rrig).job_id, []

    def look(_run_dir):
        run_dir = run_dir_of(rrig, job_id)
        seen.append((is_watched(run_dir), record_of(run_dir)["state"], (run_dir / RECORD).stat().st_size))
    launcher = launchers("lingers:pass")
    launcher.before = look
    with pytest.raises(SimulatedCrash):
        review(rrig, job_id, launcher, faults=("while-waiting",))
    assert seen == [(True, "starting", RECORD_BYTES)]
    record = record_of(run_dir_of(rrig, job_id))
    assert record["state"] == "running" and launcher.handles[0].pid in [entry["pid"] for entry in record["processes"]]
    assert job_id in unresolved_stop(rrig.jobs)             # nobody waits for it, whatever ended the waiting


def test_a_start_that_was_interrupted_is_not_recorded_as_ended(rrig, launchers):
    """Only an OSError says that no process was started."""
    job_id, launcher = validated_job(rrig).job_id, launchers("pass")

    def interrupted(_run_dir):
        raise SimulatedCrash("while the process starts")
    launcher.before = interrupted
    with pytest.raises(SimulatedCrash):
        review(rrig, job_id, launcher)
    assert record_of(run_dir_of(rrig, job_id))["state"] == "starting" and unresolved_stop(rrig.jobs)


def test_an_attempt_is_watched_by_one_command_only(tag, tmp_path):
    one, two = Termination(tmp_path, "rva-0001", tag), Termination(tmp_path, "rva-0001", tag)
    assert one.watch() and one.watch() and is_watched(tmp_path) and not two.watch()
    one.unwatch()
    assert not is_watched(tmp_path) and two.watch() and not one.watch()
    two.unwatch()


def test_a_look_of_another_command_does_not_keep_an_attempt_from_being_watched(rrig, launchers, monkeypatch):
    """is_watched locks the run directory for a moment; a start waits for that. The look ends when the start was refused
    the lock because of it, so the start has certainly met it, and no time decides (Issue #136)."""
    job_id, launcher, looks, refused, flock = validated_job(rrig).job_id, launchers("pass"), [], [], fcntl.flock

    def look(name):
        if name == "after-request":
            looks.append(os.open(run_dir_of(rrig, job_id), os.O_RDONLY))
            flock(looks[0], fcntl.LOCK_SH)

    def locked(descriptor, operation):
        try:
            flock(descriptor, operation)
        except BlockingIOError:
            if looks and not refused and os.path.sameopenfile(descriptor, looks[0]):
                refused.append(operation)
                os.close(looks[0])
            raise
    monkeypatch.setattr(fcntl, "flock", locked)
    command = reviewer(rrig, launcher, stop=within())
    command.process.fault = look
    try:
        assert command.run(job_id, apply=True).outcome == "reviewed" and looks
    finally:
        if looks and not refused:                                   # (else the refusal closed it)
            os.close(looks[0])
    assert refused == [fcntl.LOCK_EX | fcntl.LOCK_NB], "the start never met the look"


def test_the_end_on_record_is_no_lost_cause(rrig, launchers):
    """The command waited until its reviewer had crashed, recorded that, and died before it collected the run."""
    job_id = validated_job(rrig).job_id
    with pytest.raises(SimulatedCrash):
        review(rrig, job_id, launchers("crash"), faults=("before-collect",))
    assert (record_of(run_dir_of(rrig, job_id))["state"], unresolved_stop(rrig.jobs)) == ("ended", "")
    review(rrig, job_id, launchers("pass"), stop=within())
    run = of_kind(rrig, job_id, "review-run")[0]
    assert run["status"] == "interrupted" and "it crashed or was killed" in run["error"], run["error"]


def test_a_prepared_attempt_stays_one_while_the_processes_cannot_be_listed(tag, tmp_path, monkeypatch):
    """Recovered, and nothing is known of a process: that is still what the record says."""
    attempt, listdir = attempt_in(tmp_path, tag), os.listdir
    assert Termination(Path(attempt["run_dir"]), attempt["id"], tag).save("starting") == ""
    process, polls = waiter(tag)

    def fault(name):
        polls.append(name)
        raise SimulatedCrash(name)
    process.fault = fault

    def unlisted(path="."):
        if str(path) == "/proc":
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE), path)
        return listdir(path)
    with monkeypatch.context() as patch, pytest.raises(SimulatedCrash):
        patch.setattr(os, "listdir", unlisted)
        process.wait("int-1", attempt)
    record = record_of(Path(attempt["run_dir"]))
    assert polls == ["while-waiting"] and (record["state"], record["cause"]) == ("starting", "unknown")


def test_a_prepared_attempt_of_a_job_that_cannot_be_read_blocks(rrig, tag):
    run_dir = rrig.state / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
    run_dir.mkdir(parents=True)
    assert Termination(run_dir, "rva-0001", tag).save("starting") == ""
    assert "is not known" in unresolved_stop(rrig.jobs)


def test_an_attempt_can_be_seen_as_waited_for_from_the_moment_its_record_exists(rrig, launchers, monkeypatch):
    """The first look of another job takes no admission lock; the record is there while its start waits for the disk."""
    job_id, seen, fsync = validated_job(rrig).job_id, [], os.fsync

    def slow(descriptor):
        if os.readlink(f"/proc/self/fd/{descriptor}").endswith(f"/{RECORD}"):
            seen.append(unresolved_stop(rrig.jobs))
        return fsync(descriptor)
    monkeypatch.setattr(os, "fsync", slow)
    assert review(rrig, job_id, launchers("pass"), stop=within()).outcome == "reviewed" and seen == [""]


def test_a_start_between_the_two_looks_at_an_attempt_is_not_taken_for_one_nobody_waits_for(rrig, tag, monkeypatch):
    """Nobody waits for it at the first look; then its record is there, and its command waits for it."""
    run_dir = rrig.state / "runs" / "review" / "int-20260101-0001" / tag.replace("review-", "attempt-")
    run_dir.mkdir(parents=True)
    other, read = Termination(run_dir, "rva-0001", tag), Termination.read

    def between(directory, of_tag):
        assert other.watch() and other.save("starting") == ""
        return read(directory, of_tag)
    with monkeypatch.context() as patch:
        patch.setattr(Termination, "read", between)
        assert unresolved_stop(rrig.jobs) == ""
    other.unwatch()                               # (control: its command is gone)
    assert "no command waits for it" in unresolved_stop(rrig.jobs)


def test_a_stop_that_goes_on_after_it_was_given_up_is_not_written_to_a_replaced_file(tag, children, tmp_path):
    """The record of the end was a new file. No other can be made now, so the record itself is overwritten."""
    record = Termination(tmp_path, "rva-0001", tag, "cancelled")
    assert (record.save("stopping"), record.save("unconfirmed")) == ("", "")
    child = children(SLEEPS, tag=tag)
    tmp_path.chmod(0o555)
    try:
        assert record.add([child.pid]) and record.save("stopping") == ""
    finally:
        tmp_path.chmod(0o755)
    found = Termination.read(tmp_path, tag)
    assert (found.state, [identity.pid for identity in found.processes]) == ("stopping", [child.pid])
