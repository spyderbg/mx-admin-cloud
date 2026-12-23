"""Issue #134, review of PR #135 (R5): integration_review_process.life — what one look at a process says.

A module of its own: a rule that is wrong here makes the longer tests wait for their limits, instead of failing at
once."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument,unused-import

from __future__ import annotations

import dataclasses
import errno
import os
import signal
from pathlib import Path

import pytest

from feature_coordinator.integration_review_process import Life, Termination, life
from feature_coordinator.locks import ProcessIdentity

from fc_integration_worker_rig import wait_for
from test_fc_integration_review_process import NOBODY, SLEEPS, children, tag

BOOT_ID = "/proc/sys/kernel/random/boot_id"


@pytest.fixture
def child(children):
    return children(SLEEPS)


@pytest.fixture
def reading(monkeypatch):
    """reading(path, answer): what a read of this /proc file gives, or the error it raises."""
    answers, read = {}, Path.read_text

    def read_text(path, *args, **kwargs):
        answer = answers.get(str(path))
        if isinstance(answer, int):
            raise OSError(answer, os.strerror(answer), str(path))
        return read(path, *args, **kwargs) if answer is None else answer
    monkeypatch.setattr(Path, "read_text", read_text)
    return answers.__setitem__


def test_a_process_that_is_there_lives(child):
    assert life(ProcessIdentity.of_pid(child.pid)) is Life.ALIVE


def test_a_process_has_ended_when_nothing_has_its_pid(child):
    identity = ProcessIdentity.of_pid(child.pid)
    child.kill()
    child.wait(timeout=10)
    assert life(identity) is Life.TERMINATED
    assert life(ProcessIdentity(NOBODY, 1, identity.boot_id)) is Life.TERMINATED


def test_a_process_that_was_not_reaped_has_ended(child):
    identity = ProcessIdentity.of_pid(child.pid)
    os.kill(child.pid, signal.SIGKILL)
    stat = Path(f"/proc/{child.pid}/stat")
    wait_for(lambda: stat.read_text(encoding="ascii").rsplit(")", 1)[1].split()[0] == "Z", 10)
    assert life(identity) is Life.TERMINATED


@pytest.mark.parametrize("change, expected", [
    ({"boot_id": "another-boot"}, Life.TERMINATED), ({"start_ticks": -1}, Life.TERMINATED),
    ({"start_ticks": +1}, Life.UNKNOWN), ({"boot_id": "unknown"}, Life.UNKNOWN),
    ({"boot_id": "unknown", "start_ticks": +1}, Life.UNKNOWN),
    ({"boot_id": "unknown", "start_ticks": -1}, Life.TERMINATED)])
def test_the_holder_of_the_pid_is_compared_with_the_recorded_process(child, change, expected):
    """start_ticks: the holder started that much later (-1) or earlier (+1) than the recorded process."""
    now = ProcessIdentity.of_pid(child.pid)
    recorded = dataclasses.replace(now, **{**change, "start_ticks": now.start_ticks + change.get("start_ticks", 0)})
    assert life(recorded) is expected


@pytest.mark.parametrize("what, answer", [("stat", errno.EMFILE), ("stat", errno.EACCES), ("stat", ""),
                                          ("stat", "1 (x) S 1"), ("stat", errno.ENOENT), ("boot", errno.EMFILE)],
                         ids=["no-descriptor", "refused", "empty", "cut-off", "hidden", "boot-id"])
def test_a_look_that_fails_says_nothing(child, reading, what, answer):
    identity = ProcessIdentity.of_pid(child.pid)
    reading(BOOT_ID if what == "boot" else f"/proc/{child.pid}/stat", answer)
    assert life(identity) is Life.UNKNOWN


def test_a_hidden_process_that_may_not_be_asked_is_unknown(child, reading, monkeypatch):
    identity = ProcessIdentity.of_pid(child.pid)
    reading(f"/proc/{child.pid}/stat", errno.ENOENT)

    def refused(_pid, _number):
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
    monkeypatch.setattr(os, "kill", refused)
    assert life(identity) is Life.UNKNOWN


@pytest.mark.parametrize("what", ["stat", "boot"])
def test_a_process_whose_identity_could_not_be_read_is_kept_and_gets_it_later(child, reading, tmp_path, what):
    record = Termination(tmp_path, "rva-0001", "review-x")
    path = BOOT_ID if what == "boot" else f"/proc/{child.pid}/stat"
    reading(path, errno.EMFILE)
    assert record.add([child.pid, child.pid]) and not record.add([child.pid])
    [bound] = record.processes
    reading(path, None)
    assert life(bound) is Life.UNKNOWN and record.living() == [bound]          # still no authority for a signal
    assert record.add([child.pid]) and not record.add([child.pid])
    [exact] = record.processes
    assert exact == ProcessIdentity.of_pid(child.pid) and life(exact) is Life.ALIVE and bound.boot_id == "unknown"
    child.kill()
    child.wait(timeout=10)
    assert life(bound) is life(exact) is Life.TERMINATED and not record.living()


def test_a_new_process_with_the_pid_of_one_that_has_ended_is_remembered_too(child, tmp_path):
    now = ProcessIdentity.of_pid(child.pid)
    ended = dataclasses.replace(now, start_ticks=now.start_ticks - 1)
    record = Termination(tmp_path, "rva-0001", "review-x", processes=[ended])
    assert not record.living()
    assert record.add([child.pid]) and record.processes == [ended, now] and record.living() == [now]
